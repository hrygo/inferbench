"""SQLite row-insertion and cluster-state restoration helpers for MirrorImporter."""

from __future__ import annotations

import json
import posixpath
import sqlite3
from datetime import datetime, timezone
from pathlib import PurePosixPath
from collections.abc import Mapping
from typing import Any

from inferbench import MIRROR_SCHEMA_VERSION
from inferbench.ports.export import MirrorImportResult, MirrorValidationError


def _insert_experiment_and_plan(
    conn: sqlite3.Connection,
    exp: Mapping[str, Any],
    plan: Mapping[str, Any] | None,
    batch_id: str,
) -> None:
    meta = dict(exp.get("import_meta") or {})
    meta["mirror_batch_id"] = batch_id
    conn.execute(
        """
        INSERT INTO experiments (
            experiment_id, name, description, created_by, owner_name, origin,
            import_meta_json, status, resource_version, created_at, confirmed_at, finished_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(exp["experiment_id"]),
            str(exp.get("name") or exp["experiment_id"]),
            str(exp.get("description") or ""),
            str(exp.get("created_by") or "human"),
            str(exp.get("owner_name") or ""),
            "imported",
            json.dumps(meta, ensure_ascii=False),
            str(exp.get("status") or "COMPLETED"),
            int(exp.get("resource_version") or 1),
            str(exp.get("created_at") or _iso(_utc_now())),
            exp.get("confirmed_at"),
            exp.get("finished_at"),
        ),
    )
    if isinstance(plan, Mapping) and plan.get("plan_id"):
        conn.execute(
            """
            INSERT OR REPLACE INTO experiment_plans (
                plan_id, experiment_id, plan_version, plan_json,
                estimated_duration_sec, checksum_sha256, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(plan["plan_id"]),
                str(exp["experiment_id"]),
                int(plan.get("plan_version") or 1),
                json.dumps(dict(plan), ensure_ascii=False),
                int(plan.get("estimated_duration_sec") or 0),
                str(plan.get("checksum_sha256") or ""),
                str(plan.get("created_at") or _iso(_utc_now())),
            ),
        )

def _insert_run_and_stages(
    conn: sqlite3.Connection,
    run_d: Mapping[str, Any],
    stages: list[Mapping[str, Any]],
    artifact_dir: str,
) -> None:
    conn.execute(
        """
        INSERT INTO runs (
            run_id, experiment_id, plan_id, idempotency_key, load_mode,
            engine, status, artifact_dir, summary_json, started_at, ended_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(run_d["run_id"]),
            str(run_d["experiment_id"]),
            str(run_d.get("plan_id") or ""),
            str(run_d.get("idempotency_key") or f"imp-{run_d['run_id']}"),
            str(run_d.get("load_mode") or "remote"),
            str(run_d.get("engine") or "httpx"),
            str(run_d.get("status") or "COMPLETED"),
            artifact_dir,
            json.dumps(dict(run_d.get("summary") or {}), ensure_ascii=False),
            str(run_d.get("started_at") or _iso(_utc_now())),
            run_d.get("ended_at"),
        ),
    )
    for s in stages:
        conn.execute(
            """
            INSERT OR REPLACE INTO run_stages (
                stage_id, run_id, seq_no, stage_name, node_id, status,
                retry_count, gate_verdict, metrics_json, error_json, started_at, ended_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(s["stage_id"]),
                str(run_d["run_id"]),
                int(s.get("seq_no") or 1),
                str(s.get("stage_name") or ""),
                str(s.get("node_id") or ""),
                str(s.get("status") or "COMPLETED"),
                int(s.get("retry_count") or 0),
                str(s.get("gate_verdict") or "PENDING"),
                json.dumps(dict(s.get("metrics") or {}), ensure_ascii=False),
                json.dumps(s["error"], ensure_ascii=False) if s.get("error") else None,
                s.get("started_at"),
                s.get("ended_at"),
            ),
        )

def _delete_study_cascade(conn: sqlite3.Connection, study_id: str) -> None:
    arm_ids = [str(r["arm_id"]) for r in conn.execute("SELECT arm_id FROM study_arms WHERE study_id = ?", (study_id,)).fetchall()]
    if arm_ids:
        ph = ",".join("?" for _ in arm_ids)
        conn.execute(f"DELETE FROM study_arm_runs WHERE arm_id IN ({ph})", tuple(arm_ids))
    conn.execute("DELETE FROM study_waivers WHERE study_id = ?", (study_id,))
    conn.execute("DELETE FROM study_arms WHERE study_id = ?", (study_id,))
    track_ids = [str(r["track_id"]) for r in conn.execute("SELECT track_id FROM study_tracks WHERE study_id = ?", (study_id,)).fetchall()]
    if track_ids:
        ph = ",".join("?" for _ in track_ids)
        conn.execute(f"DELETE FROM study_waves WHERE track_id IN ({ph})", tuple(track_ids))
    conn.execute("DELETE FROM study_tracks WHERE study_id = ?", (study_id,))
    conn.execute("DELETE FROM studies WHERE study_id = ?", (study_id,))

def _insert_study_bundle(conn: sqlite3.Connection, bundle: Mapping[str, Any]) -> None:
    for table, rows in (
        ("studies", [bundle["study"]] if bundle.get("study") else []),
        ("study_tracks", bundle.get("tracks") or []),
        ("study_waves", bundle.get("waves") or []),
        ("study_arms", bundle.get("arms") or []),
        ("study_arm_runs", bundle.get("arm_runs") or []),
        ("study_waivers", bundle.get("waivers") or []),
    ):
        if not rows:
            continue
        valid_cols = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for row in rows:
            cols = [k for k in row.keys() if k in valid_cols]
            if not cols:
                continue
            ph = ",".join("?" for _ in cols)
            conn.execute(
                f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) VALUES ({ph})",
                tuple(row[c] for c in cols),
            )

def _restore_cluster_state(conn: sqlite3.Connection, cs: Mapping[str, Any]) -> None:
    tables = {str(r["name"]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "nodes" in tables:
        valid = {str(r["name"]) for r in conn.execute("PRAGMA table_info(nodes)").fetchall()}
        for node in cs.get("nodes") or ():
            cols = [k for k in node.keys() if k in valid]
            if cols:
                ph = ",".join("?" for _ in cols)
                conn.execute(
                    f"INSERT OR REPLACE INTO nodes ({', '.join(cols)}) VALUES ({ph})",
                    tuple(node[c] for c in cols),
                )
    if "inference_services" in tables:
        valid_svc = {str(r["name"]) for r in conn.execute("PRAGMA table_info(inference_services)").fetchall()}
        valid_mem = {str(r["name"]) for r in conn.execute("PRAGMA table_info(inference_service_members)").fetchall()}
        for svc in cs.get("services") or ():
            members = svc.get("members") or ()
            cols = [k for k in svc.keys() if k in valid_svc]
            if cols:
                ph = ",".join("?" for _ in cols)
                conn.execute(
                    f"INSERT OR REPLACE INTO inference_services ({', '.join(cols)}) VALUES ({ph})",
                    tuple(svc[c] for c in cols),
                )
            for m in members:
                mcols = [k for k in m.keys() if k in valid_mem]
                if mcols:
                    ph = ",".join("?" for _ in mcols)
                    conn.execute(
                        f"INSERT OR REPLACE INTO inference_service_members ({', '.join(mcols)}) VALUES ({ph})",
                        tuple(m[c] for c in mcols),
                    )
    if "node_topology_snapshots" in tables:
        valid_top = {str(r["name"]) for r in conn.execute("PRAGMA table_info(node_topology_snapshots)").fetchall()}
        for top in cs.get("node_topologies") or ():
            cols = [k for k in top.keys() if k in valid_top]
            if cols:
                ph = ",".join("?" for _ in cols)
                conn.execute(
                    f"INSERT OR REPLACE INTO node_topology_snapshots ({', '.join(cols)}) VALUES ({ph})",
                    tuple(top[c] for c in cols),
                )


def _dict_to_import_result(data: Mapping[str, Any]) -> MirrorImportResult:
    return MirrorImportResult(
        batch_id=str(data.get("batch_id") or ""),
        source_export_id=str(data.get("source_export_id") or ""),
        archive_sha256=str(data.get("archive_sha256") or ""),
        schema_version=str(data.get("schema_version") or MIRROR_SCHEMA_VERSION),
        profile=str(data.get("profile") or "standard"),
        bundle_label=str(data.get("bundle_label") or ""),
        source_generated_at=str(data.get("source_generated_at") or ""),
        imported_at=str(data.get("imported_at") or ""),
        conflict_policy=str(data.get("conflict_policy") or "skip"),
        is_active=bool(data.get("is_active")),
        artifact_dir=str(data.get("artifact_dir") or ""),
        domains=tuple(data.get("domains") or ()),
        counts=dict(data.get("counts") or {}),
        imported_experiments=tuple(data.get("imported_experiments") or ()),
        skipped_experiments=tuple(data.get("skipped_experiments") or ()),
        imported_runs=tuple(data.get("imported_runs") or ()),
        skipped_runs=tuple(data.get("skipped_runs") or ()),
        imported_studies=tuple(data.get("imported_studies") or ()),
        skipped_studies=tuple(data.get("skipped_studies") or ()),
        restored_cluster_state=bool(data.get("restored_cluster_state")),
        restored_metrics=bool(data.get("restored_metrics")),
        analysis_summary=dict(data.get("analysis_summary") or {}),
        warnings=tuple(data.get("warnings") or ()),
    )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse_iso(raw: str) -> datetime | None:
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


def _normalize_member_path(raw_name: str) -> str:
    if "\x00" in raw_name:
        raise MirrorValidationError(f"Blocked NUL byte in archive member path: {raw_name!r}")
    if raw_name.startswith("/") or raw_name.startswith("\\"):
        raise MirrorValidationError(f"Blocked absolute archive path: {raw_name!r}")
    normalized = posixpath.normpath(raw_name.replace("\\", "/"))
    if normalized in ("", ".", "..") or normalized.startswith("../") or "/../" in f"/{normalized}/":
        raise MirrorValidationError(f"Blocked path traversal in archive member: {raw_name!r}")
    return normalized
