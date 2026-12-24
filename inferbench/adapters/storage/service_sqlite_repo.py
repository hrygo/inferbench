"""SQLite WAL repository for logical inference services and scoped leases."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from inferbench.domain.inference_service import (
    InferenceService,
    IsolationPolicy,
    LeaseScope,
    ServiceMember,
    ServiceSource,
    TargetKind,
)
from inferbench.domain.protocol import generate_id
from inferbench.ports.errors import LeaseConflictError, NodeDrainingError

_MIGRATION_004 = Path(__file__).resolve().parent / "migrations" / "004_inference_services.sql"
_MIGRATION_005 = Path(__file__).resolve().parent / "migrations" / "005_inference_service_routing_fields.sql"


class SqliteServiceRepo:
    """Thread-safe SQLite WAL repository for InferenceService and LeaseScope tables."""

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
        if not _MIGRATION_004.exists():
            return
        ddl = _MIGRATION_004.read_text(encoding="utf-8")
        with self._write_lock, self._connect() as conn:
            conn.executescript(ddl)
            cols = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(inference_services)").fetchall()
            }
            if "dp_routing_owner" not in cols and _MIGRATION_005.exists():
                conn.executescript(_MIGRATION_005.read_text(encoding="utf-8"))

    def upsert_service(self, service: InferenceService) -> InferenceService:
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO inference_services (
                    service_id, display_name, source, target_kind, architecture, dp_size,
                    isolation_policy, status, entry_urls_json, models_json,
                    user_overrides_json, discovered_snapshot_json, topology_fingerprint,
                    created_at, updated_at, last_seen_at,
                    dp_routing_owner, effective_dp_size, attn_dp_size,
                    routing_wire_protocol, dp_detection_source, discovered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(service_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    source = excluded.source,
                    target_kind = excluded.target_kind,
                    architecture = excluded.architecture,
                    dp_size = excluded.dp_size,
                    isolation_policy = excluded.isolation_policy,
                    status = excluded.status,
                    entry_urls_json = excluded.entry_urls_json,
                    models_json = excluded.models_json,
                    user_overrides_json = excluded.user_overrides_json,
                    discovered_snapshot_json = excluded.discovered_snapshot_json,
                    topology_fingerprint = excluded.topology_fingerprint,
                    updated_at = excluded.updated_at,
                    last_seen_at = excluded.last_seen_at,
                    dp_routing_owner = excluded.dp_routing_owner,
                    effective_dp_size = excluded.effective_dp_size,
                    attn_dp_size = excluded.attn_dp_size,
                    routing_wire_protocol = excluded.routing_wire_protocol,
                    dp_detection_source = excluded.dp_detection_source,
                    discovered_at = excluded.discovered_at
                """,
                (
                    service.service_id,
                    service.display_name,
                    service.source.value,
                    service.target_kind.value,
                    service.architecture,
                    int(service.dp_size),
                    service.isolation_policy.value,
                    service.status,
                    json.dumps(list(service.entry_urls), ensure_ascii=False),
                    json.dumps(list(service.models), ensure_ascii=False),
                    json.dumps(service.user_overrides, ensure_ascii=False),
                    json.dumps(service.discovered_snapshot, ensure_ascii=False),
                    service.topology_fingerprint,
                    service.created_at,
                    service.updated_at,
                    service.last_seen_at,
                    service.dp_routing_owner,
                    int(service.effective_dp_size),
                    int(service.attn_dp_size),
                    service.routing_wire_protocol,
                    service.dp_detection_source,
                    service.discovered_at,
                ),
            )
            conn.execute(
                "DELETE FROM inference_service_members WHERE service_id = ?",
                (service.service_id,),
            )
            for member in service.members:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO inference_service_members (
                        service_id, node_id, instance_id, role,
                        physical_device_indices_json, device_attribution_source, metrics_urls_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        service.service_id,
                        member.node_id,
                        member.instance_id,
                        member.role,
                        json.dumps(list(member.physical_device_indices)),
                        member.device_attribution_source,
                        json.dumps(list(member.metrics_urls), ensure_ascii=False),
                    ),
                )
        return service

    def get_service(self, service_id: str) -> InferenceService | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM inference_services WHERE service_id = ?",
                (service_id,),
            ).fetchone()
            if not row:
                return None
            member_rows = conn.execute(
                """
                SELECT * FROM inference_service_members
                WHERE service_id = ?
                ORDER BY node_id ASC, instance_id ASC, role ASC
                """,
                (service_id,),
            ).fetchall()
        return self._row_to_service(row, member_rows)

    def list_services(
        self,
        *,
        source: str | None = None,
        target_kind: str | None = None,
        status: str | None = None,
        node_id: str | None = None,
    ) -> list[InferenceService]:
        clauses: list[str] = []
        params: list[str] = []
        if source:
            clauses.append("s.source = ?")
            params.append(source)
        if target_kind:
            clauses.append("s.target_kind = ?")
            params.append(target_kind)
        if status:
            clauses.append("s.status = ?")
            params.append(status)
        if node_id:
            clauses.append(
                "EXISTS (SELECT 1 FROM inference_service_members m "
                "WHERE m.service_id = s.service_id AND m.node_id = ?)"
            )
            params.append(node_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT s.* FROM inference_services s {where} ORDER BY s.updated_at DESC, s.service_id ASC",
                params,
            ).fetchall()
            if not rows:
                return []
            svc_ids = [str(r["service_id"]) for r in rows]
            placeholders = ",".join("?" for _ in svc_ids)
            member_rows = conn.execute(
                f"""
                SELECT * FROM inference_service_members
                WHERE service_id IN ({placeholders})
                ORDER BY node_id ASC, instance_id ASC, role ASC
                """,
                svc_ids,
            ).fetchall()
        members_by_svc: dict[str, list[sqlite3.Row]] = {}
        for mr in member_rows:
            members_by_svc.setdefault(str(mr["service_id"]), []).append(mr)
        return [self._row_to_service(r, members_by_svc.get(str(r["service_id"]), [])) for r in rows]

    def delete_service(self, service_id: str) -> bool:
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM inference_services WHERE service_id = ?",
                (service_id,),
            )
            return cur.rowcount > 0

    def list_lease_scopes_for_node(self, node_id: str, *, now_iso: str | None = None) -> list[LeaseScope]:
        clauses = ["node_id = ?"]
        params: list[str] = [node_id]
        if now_iso:
            clauses.append("expires_at > ?")
            params.append(now_iso)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM lease_scopes WHERE {' AND '.join(clauses)} ORDER BY acquired_at ASC",
                params,
            ).fetchall()
        return [self._row_to_lease_scope(r) for r in rows]

    def list_lease_scopes_for_service(self, service_id: str, *, now_iso: str | None = None) -> list[LeaseScope]:
        clauses = ["service_id = ?"]
        params: list[str] = [service_id]
        if now_iso:
            clauses.append("expires_at > ?")
            params.append(now_iso)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM lease_scopes WHERE {' AND '.join(clauses)} ORDER BY acquired_at ASC",
                params,
            ).fetchall()
        return [self._row_to_lease_scope(r) for r in rows]

    def list_active_lease_scopes(self, *, now_iso: str) -> list[LeaseScope]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM lease_scopes WHERE expires_at > ? ORDER BY node_id ASC, acquired_at ASC",
                (now_iso,),
            ).fetchall()
        return [self._row_to_lease_scope(r) for r in rows]

    @staticmethod
    def _has_legacy_leases_table(conn: sqlite3.Connection) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'leases'"
        ).fetchone()
        return row is not None

    def acquire_lease_scopes(
        self,
        scopes: Sequence[LeaseScope],
        *,
        now_iso: str,
    ) -> list[LeaseScope]:
        """Atomically acquire one or more node/device lease scopes in a single BEGIN IMMEDIATE transaction."""
        if not scopes:
            return []
        ordered = sorted(scopes, key=lambda s: (s.node_id, s.scope_id))
        acquired: list[LeaseScope] = []

        with self._write_lock:
            conn = sqlite3.connect(
                str(self._db_path),
                timeout=30.0,
                check_same_thread=False,
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA foreign_keys = ON;")
            try:
                conn.execute("BEGIN IMMEDIATE")
                has_legacy = self._has_legacy_leases_table(conn)
                conn.execute("DELETE FROM lease_scopes WHERE expires_at <= ?", (now_iso,))
                if has_legacy:
                    conn.execute("DELETE FROM leases WHERE expires_at <= ?", (now_iso,))

                for scope in ordered:
                    # A rollout draining reservation blocks only new run_ids.
                    # Existing lease renewals keep their bump-free renewal path.
                    owns_active_scope = conn.execute(
                        "SELECT 1 FROM lease_scopes WHERE node_id = ? AND run_id = ? "
                        "AND expires_at > ? LIMIT 1",
                        (scope.node_id, scope.run_id, now_iso),
                    ).fetchone()
                    if owns_active_scope is None:
                        draining = conn.execute(
                            "SELECT draining_rollout_id FROM nodes WHERE node_id = ?",
                            (scope.node_id,),
                        ).fetchone()
                        if draining is not None and str(draining["draining_rollout_id"] or ""):
                            raise NodeDrainingError(
                                f"Node {scope.node_id} is draining for upgrade rollout "
                                f"{draining['draining_rollout_id']}; retry after the rollout finishes"
                            )

                    # 1. Check conflict against active lease_scopes on this node.
                    existing_rows = conn.execute(
                        "SELECT * FROM lease_scopes WHERE node_id = ? AND expires_at > ?",
                        (scope.node_id, now_iso),
                    ).fetchall()
                    for erow in existing_rows:
                        existing = self._row_to_lease_scope(erow)
                        if existing.run_id == scope.run_id:
                            continue
                        if scope.conflicts_with(existing):
                            owner = existing.owner_name or existing.holder or "unknown"
                            exp_txt = existing.experiment_id or "unknown"
                            scope_txt = (
                                f"devices={list(existing.device_scope)}"
                                if existing.device_scope is not None
                                else "exclusive_node"
                            )
                            raise LeaseConflictError(
                                f"Node {scope.node_id} ({scope_txt}) is leased by {owner} "
                                f"(run={existing.run_id}, experiment={exp_txt}) until {existing.expires_at}"
                            )

                    # 2. Check conflict against legacy whole-node leases table.
                    if has_legacy:
                        legacy = conn.execute(
                            "SELECT * FROM leases WHERE node_id = ? AND expires_at > ?",
                            (scope.node_id, now_iso),
                        ).fetchone()
                        if legacy is not None and str(legacy["run_id"]) != scope.run_id:
                            owner = str(legacy["owner_name"] or legacy["holder"] or "unknown")
                            exp_txt = str(legacy["experiment_id"] or "unknown")
                            raise LeaseConflictError(
                                f"Node {scope.node_id} is leased by {owner} "
                                f"(run={legacy['run_id']}, experiment={exp_txt}) until {legacy['expires_at']}"
                            )

                # All checks passed; write every scope atomically.
                for scope in ordered:
                    scope_id = scope.scope_id or generate_id("lsc")
                    eff_scope = LeaseScope(
                        scope_id=scope_id,
                        node_id=scope.node_id,
                        service_id=scope.service_id,
                        run_id=scope.run_id,
                        experiment_id=scope.experiment_id,
                        idempotency_key=scope.idempotency_key,
                        holder=scope.holder,
                        owner_name=scope.owner_name,
                        device_scope=scope.device_scope,
                        acquired_at=scope.acquired_at or now_iso,
                        expires_at=scope.expires_at,
                    )
                    dev_json = (
                        None
                        if eff_scope.device_scope is None
                        else json.dumps(list(eff_scope.device_scope))
                    )
                    conn.execute(
                        "DELETE FROM lease_scopes WHERE node_id = ? AND run_id = ?",
                        (eff_scope.node_id, eff_scope.run_id),
                    )
                    conn.execute(
                        """
                        INSERT INTO lease_scopes (
                            scope_id, node_id, service_id, run_id, experiment_id,
                            idempotency_key, holder, owner_name, device_scope_json,
                            acquired_at, expires_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            eff_scope.scope_id,
                            eff_scope.node_id,
                            eff_scope.service_id,
                            eff_scope.run_id,
                            eff_scope.experiment_id,
                            eff_scope.idempotency_key,
                            eff_scope.holder,
                            eff_scope.owner_name,
                            dev_json,
                            eff_scope.acquired_at,
                            eff_scope.expires_at,
                        ),
                    )
                    if has_legacy and eff_scope.device_scope is None:
                        conn.execute(
                            """
                            INSERT INTO leases (
                                node_id, run_id, idempotency_key, holder, owner_name,
                                experiment_id, acquired_at, expires_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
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
                                eff_scope.node_id,
                                eff_scope.run_id,
                                eff_scope.idempotency_key,
                                eff_scope.holder,
                                eff_scope.owner_name,
                                eff_scope.experiment_id,
                                eff_scope.acquired_at,
                                eff_scope.expires_at,
                            ),
                        )
                    acquired.append(eff_scope)

                conn.execute("COMMIT")
                return acquired
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    def release_lease_scopes(
        self,
        run_id: str,
        *,
        node_ids: Sequence[str] | None = None,
    ) -> int:
        with self._write_lock, self._connect() as conn:
            has_legacy = self._has_legacy_leases_table(conn)
            if node_ids:
                nids = [str(n) for n in node_ids if str(n)]
                if not nids:
                    return 0
                placeholders = ",".join("?" for _ in nids)
                cur = conn.execute(
                    f"DELETE FROM lease_scopes WHERE run_id = ? AND node_id IN ({placeholders})",
                    [run_id, *nids],
                )
                if has_legacy:
                    conn.execute(
                        f"DELETE FROM leases WHERE run_id = ? AND node_id IN ({placeholders})",
                        [run_id, *nids],
                    )
                return cur.rowcount
            cur = conn.execute("DELETE FROM lease_scopes WHERE run_id = ?", (run_id,))
            if has_legacy:
                conn.execute("DELETE FROM leases WHERE run_id = ?", (run_id,))
            return cur.rowcount

    def renew_lease_scopes(self, run_id: str, *, new_expires_at: str) -> int:
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE lease_scopes SET expires_at = ? WHERE run_id = ?",
                (new_expires_at, run_id),
            )
            if self._has_legacy_leases_table(conn):
                conn.execute(
                    "UPDATE leases SET expires_at = ? WHERE run_id = ?",
                    (new_expires_at, run_id),
                )
            return cur.rowcount

    def purge_expired_lease_scopes(self, now_iso: str) -> int:
        with self._write_lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM lease_scopes WHERE expires_at <= ?", (now_iso,))
            return cur.rowcount

    def _row_to_service(self, row: sqlite3.Row, member_rows: list[sqlite3.Row]) -> InferenceService:
        members = tuple(
            ServiceMember(
                node_id=str(mr["node_id"]),
                instance_id=str(mr["instance_id"] or ""),
                role=str(mr["role"] or "unified"),
                physical_device_indices=tuple(
                    int(x) for x in json.loads(mr["physical_device_indices_json"] or "[]")
                ),
                device_attribution_source=str(mr["device_attribution_source"] or "unknown"),
                metrics_urls=tuple(str(u) for u in json.loads(mr["metrics_urls_json"] or "[]")),
            )
            for mr in member_rows
        )
        return InferenceService(
            service_id=str(row["service_id"]),
            display_name=str(row["display_name"]),
            source=ServiceSource(str(row["source"])),
            target_kind=TargetKind(str(row["target_kind"])),
            entry_urls=tuple(str(u) for u in json.loads(row["entry_urls_json"] or "[]")),
            models=tuple(str(m) for m in json.loads(row["models_json"] or "[]")),
            architecture=str(row["architecture"] or "standalone"),
            dp_size=max(1, int(row["dp_size"] or 1)),
            members=members,
            isolation_policy=IsolationPolicy(str(row["isolation_policy"] or "exclusive_nodes")),
            topology_fingerprint=str(row["topology_fingerprint"] or ""),
            status=str(row["status"] or "active"),
            user_overrides=dict(json.loads(row["user_overrides_json"] or "{}")),
            discovered_snapshot=dict(json.loads(row["discovered_snapshot_json"] or "{}")),
            created_at=str(row["created_at"] or ""),
            updated_at=str(row["updated_at"] or ""),
            last_seen_at=str(row["last_seen_at"]) if row["last_seen_at"] else None,
            dp_routing_owner=str(row["dp_routing_owner"] or "unknown") if "dp_routing_owner" in row.keys() else "unknown",
            effective_dp_size=max(
                1,
                int(row["effective_dp_size"] or 1)
                if "effective_dp_size" in row.keys() and row["effective_dp_size"] is not None
                else int(row["dp_size"] or 1),
            ),
            attn_dp_size=max(1, int(row["attn_dp_size"] or 1)) if "attn_dp_size" in row.keys() else 1,
            routing_wire_protocol=str(row["routing_wire_protocol"] or "none") if "routing_wire_protocol" in row.keys() else "none",
            dp_detection_source=str(row["dp_detection_source"] or "unknown") if "dp_detection_source" in row.keys() else "unknown",
            discovered_at=str(row["discovered_at"]) if "discovered_at" in row.keys() and row["discovered_at"] else None,
        )

    @staticmethod
    def _row_to_lease_scope(row: sqlite3.Row) -> LeaseScope:
        raw_scope = row["device_scope_json"]
        device_scope = (
            None
            if raw_scope is None
            else tuple(int(x) for x in json.loads(raw_scope or "[]"))
        )
        return LeaseScope(
            scope_id=str(row["scope_id"]),
            node_id=str(row["node_id"]),
            service_id=str(row["service_id"] or ""),
            run_id=str(row["run_id"]),
            experiment_id=str(row["experiment_id"] or ""),
            idempotency_key=str(row["idempotency_key"]),
            holder=str(row["holder"]),
            owner_name=str(row["owner_name"] or ""),
            device_scope=device_scope,
            acquired_at=str(row["acquired_at"]),
            expires_at=str(row["expires_at"]),
        )
