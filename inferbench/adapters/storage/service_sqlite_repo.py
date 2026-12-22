"""SQLite WAL repository for logical inference services and scoped leases."""

from __future__ import annotations

import json
import sqlite3
import threading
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

_MIGRATION_004 = Path(__file__).resolve().parent / "migrations" / "004_inference_services.sql"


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

    def upsert_service(self, service: InferenceService) -> InferenceService:
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO inference_services (
                    service_id, display_name, source, target_kind, architecture, dp_size,
                    isolation_policy, status, entry_urls_json, models_json,
                    user_overrides_json, discovered_snapshot_json, topology_fingerprint,
                    created_at, updated_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    last_seen_at = excluded.last_seen_at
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
