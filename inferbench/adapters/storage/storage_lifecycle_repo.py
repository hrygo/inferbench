"""SQLite metadata repository for control-plane local file artifact lifecycle GC (Issue #210)."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from inferbench.domain.retention_policy import ProtectedRunSet


def _parse_iso(raw: str | None) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _safe_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


class SqliteStorageLifecycleRepo:
    """Queries 4-way run reference guards and synchronizes `control_exports` expiration atomically."""

    def __init__(self, db_path: Path | str, *, write_lock: threading.RLock | None = None) -> None:
        self._db_path = Path(db_path)
        self._write_lock = write_lock or threading.RLock()

    @property
    def write_lock(self) -> threading.RLock:
        return self._write_lock

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self._db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000;")
        try:
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _existing_tables(conn: sqlite3.Connection) -> set[str]:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        return {str(r["name"]) for r in rows}

    def list_known_node_identities(self) -> list[tuple[str, str]]:
        if not self._db_path.is_file():
            return []
        with self._connect() as conn:
            if "nodes" not in self._existing_tables(conn):
                return []
            rows = conn.execute("SELECT node_id, host_ip FROM nodes ORDER BY node_id ASC").fetchall()
            return [(str(r["node_id"] or ""), str(r["host_ip"] or "")) for r in rows if r["node_id"]]

    def _runs_for_experiments(self, conn: sqlite3.Connection, exp_ids: set[str]) -> set[str]:
        clean_ids = [eid for eid in exp_ids if eid]
        if not clean_ids:
            return set()
        ph = ",".join("?" for _ in clean_ids)
        rows = conn.execute(
            f"SELECT run_id FROM runs WHERE experiment_id IN ({ph})",
            tuple(clean_ids),
        ).fetchall()
        return {str(r["run_id"]) for r in rows if r["run_id"]}

    def collect_protected_runs(
        self,
        *,
        now_iso: str,
        extra_export_scopes: Sequence[Mapping[str, Any]] = (),
    ) -> tuple[ProtectedRunSet, bool]:
        if not self._db_path.is_file():
            return self._evaluate_export_scopes_without_db(extra_export_scopes)

        now_dt = _parse_iso(now_iso) or datetime.now(timezone.utc)
        non_terminal: set[str] = set()
        active_leases: set[str] = set()
        unarchived_studies: set[str] = set()
        active_exports: set[str] = set()
        protect_all_for_export = False
        broad_exclusions: list[set[str]] = []
        active_preflight_export = False

        with self._connect() as conn:
            tables = self._existing_tables(conn)
            has_runs = "runs" in tables

            # 1. Non-terminal runs / experiments / running control_jobs
            if has_runs:
                for row in conn.execute(
                    "SELECT run_id FROM runs "
                    "WHERE ended_at IS NULL OR TRIM(ended_at) = '' "
                    "OR UPPER(COALESCE(status, '')) NOT IN ('COMPLETED', 'FAILED', 'ABORTED')"
                ).fetchall():
                    if row["run_id"]:
                        non_terminal.add(str(row["run_id"]))
                if "experiments" in tables:
                    for row in conn.execute(
                        "SELECT r.run_id FROM runs r "
                        "JOIN experiments e ON e.experiment_id = r.experiment_id "
                        "WHERE UPPER(COALESCE(e.status, '')) IN ('CONFIRMED', 'RUNNING')"
                    ).fetchall():
                        if row["run_id"]:
                            non_terminal.add(str(row["run_id"]))
                if "control_jobs" in tables:
                    job_exp_ids: set[str] = set()
                    for row in conn.execute(
                        "SELECT payload_json FROM control_jobs "
                        "WHERE LOWER(COALESCE(status, '')) IN ('running', 'pending', 'queued')"
                    ).fetchall():
                        payload = _safe_json_dict(row["payload_json"])
                        rid = str(payload.get("run_id") or "").strip()
                        eid = str(payload.get("experiment_id") or "").strip()
                        if rid:
                            non_terminal.add(rid)
                        if eid:
                            job_exp_ids.add(eid)
                    non_terminal.update(self._runs_for_experiments(conn, job_exp_ids))

            # 2. Active node leases & device-scoped leases
            lease_exp_ids: set[str] = set()
            for tbl in ("leases", "lease_scopes"):
                if tbl not in tables:
                    continue
                for row in conn.execute(
                    f"SELECT run_id, experiment_id, expires_at FROM {tbl}"
                ).fetchall():
                    exp_dt = _parse_iso(row["expires_at"])
                    if exp_dt is None or exp_dt <= now_dt:
                        continue
                    rid = str(row["run_id"] or "").strip()
                    eid = str(row["experiment_id"] or "").strip()
                    if rid:
                        active_leases.add(rid)
                    if eid:
                        lease_exp_ids.add(eid)
            if has_runs and lease_exp_ids:
                active_leases.update(self._runs_for_experiments(conn, lease_exp_ids))

            # 3. Unarchived A/B/N Studies (study_arms.backfill_run_id, study_arms.experiment_id, study_arm_runs.run_id)
            if "studies" in tables and "study_arms" in tables:
                for row in conn.execute(
                    "SELECT DISTINCT a.backfill_run_id AS run_id "
                    "FROM study_arms a JOIN studies s ON s.study_id = a.study_id "
                    "WHERE UPPER(COALESCE(s.status, '')) != 'ARCHIVED' "
                    "AND a.backfill_run_id IS NOT NULL AND TRIM(a.backfill_run_id) != ''"
                ).fetchall():
                    unarchived_studies.add(str(row["run_id"]))
                if has_runs:
                    for row in conn.execute(
                        "SELECT DISTINCT r.run_id AS run_id "
                        "FROM study_arms a "
                        "JOIN studies s ON s.study_id = a.study_id "
                        "JOIN runs r ON r.experiment_id = a.experiment_id "
                        "WHERE UPPER(COALESCE(s.status, '')) != 'ARCHIVED' "
                        "AND a.experiment_id IS NOT NULL AND TRIM(a.experiment_id) != ''"
                    ).fetchall():
                        unarchived_studies.add(str(row["run_id"]))
                if "study_arm_runs" in tables:
                    for row in conn.execute(
                        "SELECT DISTINCT sar.run_id AS run_id "
                        "FROM study_arm_runs sar "
                        "JOIN study_arms a ON a.arm_id = sar.arm_id "
                        "JOIN studies s ON s.study_id = a.study_id "
                        "WHERE UPPER(COALESCE(s.status, '')) != 'ARCHIVED' "
                        "AND sar.run_id IS NOT NULL AND TRIM(sar.run_id) != ''"
                    ).fetchall():
                        unarchived_studies.add(str(row["run_id"]))

            # 4. Active mirror exports (persisted 'running' rows + in-flight service scopes)
            all_scopes: list[Mapping[str, Any]] = [dict(s) for s in extra_export_scopes if isinstance(s, Mapping)]
            if "control_exports" in tables:
                for row in conn.execute(
                    "SELECT payload_json FROM control_exports "
                    "WHERE LOWER(COALESCE(status, '')) IN ('running', 'pending', 'queued')"
                ).fetchall():
                    payload = _safe_json_dict(row["payload_json"])
                    raw_scope = payload.get("scope")
                    if isinstance(raw_scope, Mapping) and raw_scope:
                        all_scopes.append(dict(raw_scope))
                    else:
                        domains = set(payload.get("domains") or ("experiments", "preflight"))
                        all_scopes.append(
                            {
                                "mode": "recent_or_all",
                                "include_experiments": "experiments" in domains,
                                "include_preflight": "preflight" in domains,
                            }
                        )

            for sc in all_scopes:
                if self._scope_includes_preflight(sc):
                    active_preflight_export = True
                if not self._scope_includes_experiments(sc):
                    continue
                mode = str(sc.get("mode") or "recent_or_all").strip()
                exp_ids = {str(x).strip() for x in (sc.get("experiment_ids") or ()) if str(x).strip()}
                study_ids = [str(x).strip() for x in (sc.get("study_ids") or ()) if str(x).strip()]
                excl_ids = {str(x).strip() for x in (sc.get("exclude_experiment_ids") or ()) if str(x).strip()}

                if mode == "experiments" and exp_ids and not study_ids:
                    if has_runs:
                        active_exports.update(self._runs_for_experiments(conn, exp_ids - excl_ids))
                elif mode == "studies" and study_ids and "study_arms" in tables:
                    ph = ",".join("?" for _ in study_ids)
                    st_exp_ids = set(exp_ids)
                    for r in conn.execute(
                        f"SELECT backfill_run_id, experiment_id FROM study_arms WHERE study_id IN ({ph})",
                        tuple(study_ids),
                    ).fetchall():
                        if r["backfill_run_id"]:
                            active_exports.add(str(r["backfill_run_id"]))
                        if r["experiment_id"]:
                            st_exp_ids.add(str(r["experiment_id"]))
                    if "study_arm_runs" in tables:
                        for r in conn.execute(
                            f"SELECT sar.run_id FROM study_arm_runs sar "
                            f"JOIN study_arms a ON a.arm_id = sar.arm_id WHERE a.study_id IN ({ph})",
                            tuple(study_ids),
                        ).fetchall():
                            if r["run_id"]:
                                active_exports.add(str(r["run_id"]))
                    if has_runs and st_exp_ids:
                        active_exports.update(self._runs_for_experiments(conn, st_exp_ids - excl_ids))
                else:
                    protect_all_for_export = True
                    broad_exclusions.append(excl_ids)

        common_excluded: frozenset[str] = (
            frozenset(set.intersection(*broad_exclusions))
            if (protect_all_for_export and broad_exclusions)
            else frozenset()
        )
        return (
            ProtectedRunSet(
                non_terminal_run_ids=frozenset(non_terminal),
                active_lease_run_ids=frozenset(active_leases),
                unarchived_study_run_ids=frozenset(unarchived_studies),
                active_export_run_ids=frozenset(active_exports),
                protect_all_runs_for_export=protect_all_for_export,
                excluded_export_experiment_ids=common_excluded,
            ),
            active_preflight_export,
        )

    @classmethod
    def _evaluate_export_scopes_without_db(
        cls,
        scopes: Sequence[Mapping[str, Any]],
    ) -> tuple[ProtectedRunSet, bool]:
        pf = any(cls._scope_includes_preflight(sc) for sc in scopes if isinstance(sc, Mapping))
        exp = any(cls._scope_includes_experiments(sc) for sc in scopes if isinstance(sc, Mapping))
        return ProtectedRunSet(protect_all_runs_for_export=exp), pf

    @staticmethod
    def _scope_includes_preflight(scope: Mapping[str, Any]) -> bool:
        profile = str(scope.get("profile") or "standard").strip().lower()
        sens = str(scope.get("sensitivity_mode") or "internal_raw").strip().lower()
        if profile == "lightweight" or sens == "redacted":
            return False
        return bool(scope.get("include_preflight", True))

    @staticmethod
    def _scope_includes_experiments(scope: Mapping[str, Any]) -> bool:
        mode = str(scope.get("mode") or "recent_or_all").strip().lower()
        if mode == "cluster_metrics_only":
            return False
        return bool(scope.get("include_experiments", True))

    def list_local_run_records(self) -> list[dict[str, Any]]:
        if not self._db_path.is_file():
            return []
        with self._connect() as conn:
            tables = self._existing_tables(conn)
            if "runs" not in tables:
                return []
            if "experiments" in tables:
                rows = conn.execute(
                    "SELECT r.run_id, r.experiment_id, r.status, r.artifact_dir, r.started_at, r.ended_at, "
                    "COALESCE(e.origin, 'local') AS exp_origin, COALESCE(e.status, '') AS exp_status, "
                    "COALESCE(e.created_at, '') AS exp_created_at "
                    "FROM runs r LEFT JOIN experiments e ON e.experiment_id = r.experiment_id"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT run_id, experiment_id, status, artifact_dir, started_at, ended_at, "
                    "'local' AS exp_origin, '' AS exp_status, '' AS exp_created_at FROM runs"
                ).fetchall()
            return [
                {
                    "run_id": str(r["run_id"] or ""),
                    "experiment_id": str(r["experiment_id"] or ""),
                    "status": str(r["status"] or ""),
                    "artifact_dir": str(r["artifact_dir"] or ""),
                    "started_at": str(r["started_at"] or ""),
                    "ended_at": str(r["ended_at"] or ""),
                    "exp_origin": str(r["exp_origin"] or "local"),
                    "exp_status": str(r["exp_status"] or ""),
                    "exp_created_at": str(r["exp_created_at"] or ""),
                }
                for r in rows
                if r["run_id"]
            ]

    def list_export_records(self) -> list[dict[str, Any]]:
        if not self._db_path.is_file():
            return []
        with self._connect() as conn:
            if "control_exports" not in self._existing_tables(conn):
                return []
            rows = conn.execute(
                "SELECT export_id, status, payload_json, updated_at FROM control_exports ORDER BY updated_at DESC"
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                payload = _safe_json_dict(r["payload_json"])
                eid = str(r["export_id"] or payload.get("export_id") or "")
                if not eid:
                    continue
                payload["export_id"] = eid
                payload["status"] = str(r["status"] or payload.get("status") or "")
                payload.setdefault("updated_at", str(r["updated_at"] or ""))
                out.append(payload)
            return out

    def mark_export_expired(
        self,
        export_id: str,
        *,
        now_iso: str,
        reason: str = "retention_expired",
    ) -> dict[str, Any] | None:
        if not self._db_path.is_file():
            return None
        with self._write_lock, self._connect() as conn:
            if "control_exports" not in self._existing_tables(conn):
                return None
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT status, payload_json FROM control_exports WHERE export_id = ?",
                    (export_id,),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    return None
                cur_status = str(row["status"] or "").strip().lower()
                if cur_status in ("running", "pending", "queued"):
                    conn.rollback()
                    return None
                payload = _safe_json_dict(row["payload_json"])
                payload["export_id"] = export_id
                payload["status"] = "expired"
                payload["stage"] = "expired"
                payload["stage_label"] = "导出归档已过期回收"
                payload["archive_path"] = ""
                payload["expired_at"] = now_iso
                payload["expired_reason"] = reason
                payload["updated_at"] = now_iso
                payload.pop("download_url", None)
                conn.execute(
                    "UPDATE control_exports SET status = 'expired', payload_json = ?, updated_at = ? "
                    "WHERE export_id = ?",
                    (json.dumps(payload, ensure_ascii=False), now_iso, export_id),
                )
                conn.commit()
                return payload
            except Exception:
                conn.rollback()
                raise

    def list_active_stage_references(self, *, now_iso: str) -> dict[str, set[str]]:
        refs: dict[str, set[str]] = {
            "staged_tokens": set(),
            "sha256": set(),
            "filenames": set(),
            "file_paths": set(),
        }
        if not self._db_path.is_file():
            return refs
        now_dt = _parse_iso(now_iso) or datetime.now(timezone.utc)
        with self._connect() as conn:
            if "mirror_import_stages" not in self._existing_tables(conn):
                return refs
            rows = conn.execute(
                "SELECT staged_token, archive_sha256, filename, file_path, status, expires_at "
                "FROM mirror_import_stages WHERE status IN ('staged', 'committing')"
            ).fetchall()
            for r in rows:
                st = str(r["status"] or "").strip().lower()
                exp_dt = _parse_iso(r["expires_at"])
                if st != "committing" and (exp_dt is None or exp_dt <= now_dt):
                    continue
                tok = str(r["staged_token"] or "").strip()
                sha = str(r["archive_sha256"] or "").strip().lower()
                fname = str(r["filename"] or "").strip()
                fpath = str(r["file_path"] or "").strip()
                if tok:
                    refs["staged_tokens"].add(tok)
                if sha:
                    refs["sha256"].add(sha)
                if fname:
                    refs["filenames"].add(fname)
                if fpath:
                    refs["file_paths"].add(fpath)
        return refs
