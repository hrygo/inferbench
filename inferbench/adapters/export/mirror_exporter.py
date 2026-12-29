"""Single-pass streaming exporter for inferbench.mirror.v2 (Header-First + Trailing Manifest)."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import sqlite3
import tarfile
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from inferbench import MIRROR_SCHEMA_VERSION, __version__
from inferbench.adapters.export.cluster_metrics_mirror import (
    WIDE_SCHEMA_DOC,
    collect_cluster_state_payload,
    materialize_instance_metrics_stream,
)
from inferbench.domain.env_snapshot import ENV_SNAPSHOT_FILENAME, build_environment_snapshot
from inferbench.domain.fleet_snapshot import DeterministicAnonymizer, sanitize_telemetry_row
from inferbench.domain.policies import redact_text, scan_text_for_secrets
from inferbench.domain.retention_policy import (
    attribute_preflight_filename,
    sanitize_preflight_token,
)
from inferbench.domain.topology import is_conforming_topology_instance
from inferbench.ports.export import (
    MirrorExportScope,
    MirrorPreviewResult,
    SecretLeakBlockedError,
)

_CHUNK_BYTES = 1024 * 1024  # 1 MiB streaming chunk
_LARGE_FILE_THRESHOLD = 4 * 1024 * 1024  # 4 MiB threshold for streaming fileobj
_TEXT_EXTS = {".json", ".txt", ".log", ".md", ".yaml", ".yml", ".csv", ".jsonl"}
_PRECOMPRESSED_EXTS = {
    ".gz", ".tgz", ".zip", ".tar", ".png", ".jpg", ".jpeg", ".webp", ".xz", ".bz2", ".zst"
}
_NS_PER_SEC = 1_000_000_000
_PREVIEW_SAMPLE_LIMIT = 64
_PROGRESS_ROW_INTERVAL = 200
_PROGRESS_TIME_INTERVAL_SEC = 0.15


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_window_ns(window: str, now_ns: int) -> int:
    text = str(window or "24h").strip().lower()
    mult = 3600
    num = 24
    if text.endswith("h") and text[:-1].isdigit():
        num = int(text[:-1])
        mult = 3600
    elif text.endswith("d") and text[:-1].isdigit():
        num = int(text[:-1])
        mult = 86400
    elif text.endswith("m") and text[:-1].isdigit():
        num = int(text[:-1])
        mult = 60
    return max(0, now_ns - num * mult * _NS_PER_SEC)


def _sanitize_text(text: str, *, auto_redact: bool, source_label: str) -> str:
    if auto_redact:
        return redact_text(text)
    hits = scan_text_for_secrets(text)
    if hits:
        raise SecretLeakBlockedError(
            f"Secret leak detected in {source_label} (auto_redact=false): {', '.join(hits)}",
            hits=tuple(hits),
        )
    return text


def _sanitize_json_bytes(obj: Any, *, auto_redact: bool, source_label: str) -> bytes:
    raw = json.dumps(obj, ensure_ascii=False, indent=2)
    cleaned = _sanitize_text(raw, auto_redact=auto_redact, source_label=source_label)
    return cleaned.encode("utf-8")


def _sha256_file_chunked(
    path: Path,
    *,
    on_chunk: Callable[[int, int], None] | None = None,
) -> tuple[str, int]:
    h = hashlib.sha256()
    total = 0
    file_size = 0
    if on_chunk is not None:
        try:
            file_size = path.stat().st_size
        except OSError:
            file_size = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
            if on_chunk is not None and file_size > 0:
                on_chunk(total, file_size)
    return h.hexdigest(), total


class _ProgressFileReader:
    """Thin file wrapper that reports read progress during tarfile.addfile streaming."""

    def __init__(
        self,
        fh: Any,
        total_bytes: int,
        on_progress: Callable[[int, int], None] | None,
    ) -> None:
        self._fh = fh
        self._total = max(1, int(total_bytes))
        self._read = 0
        self._on_progress = on_progress
        self._last_ts = 0.0

    def read(self, size: int = -1) -> bytes:
        data = self._fh.read(size)
        if data:
            self._read += len(data)
            if self._on_progress is not None:
                now = time.monotonic()
                if self._read >= self._total or (now - self._last_ts) >= _PROGRESS_TIME_INTERVAL_SEC:
                    self._last_ts = now
                    self._on_progress(self._read, self._total)
        return data


def _estimate_artifact_compressed_bytes(path: Path, size: int) -> int:
    ext = path.suffix.lower()
    if ext in _PRECOMPRESSED_EXTS:
        return size
    if ext in _TEXT_EXTS:
        return max(64, int(size * 0.25))
    return max(64, int(size * 0.85))


class MirrorExporter:
    """Streams full-dimensional inferbench.mirror.v2 archives without loading large files into RAM."""

    def __init__(
        self,
        repo: Any,
        *,
        artifact_root: Path,
        telemetry_db_path: Path | None = None,
        service_repo: Any | None = None,
        preflight_keep_per_node: int = 1,
    ) -> None:
        self._repo = repo
        self._control_db_path = Path(getattr(repo, "db_path", getattr(repo, "_db_path", "")))
        self._artifact_root = Path(artifact_root)
        self._telemetry_db_path = Path(telemetry_db_path) if telemetry_db_path else None
        self._service_repo = service_repo
        self._preflight_keep_per_node = max(1, int(preflight_keep_per_node))

    def _known_node_identities_and_online(self) -> tuple[list[tuple[str, str]], set[str]]:
        known: list[tuple[str, str]] = []
        online_ids: set[str] = set()
        list_nodes = getattr(self._repo, "list_nodes", None)
        if callable(list_nodes):
            try:
                for node in list_nodes():
                    nid = str(getattr(node, "node_id", "") or "").strip()
                    hip = str(getattr(node, "host_ip", "") or "").strip()
                    raw_st = getattr(node, "status", "")
                    st = str(getattr(raw_st, "value", raw_st) or "").strip().lower()
                    if nid:
                        known.append((nid, hip))
                        if st == "online":
                            online_ids.add(nid)
            except Exception:
                pass
        return known, online_ids

    def _resolve_service_member_nodes(self, service_ids: set[str]) -> set[str]:
        clean_sids = {str(s).strip() for s in service_ids if str(s).strip()}
        if not clean_sids:
            return set()
        member_nodes: set[str] = set()
        if self._service_repo is not None:
            get_service = getattr(self._service_repo, "get_service", None)
            if callable(get_service):
                for sid in clean_sids:
                    try:
                        svc = get_service(sid)
                        if svc is not None and hasattr(svc, "member_node_ids"):
                            member_nodes.update(str(n).strip() for n in svc.member_node_ids() if str(n).strip())
                    except Exception:
                        pass
        if self._control_db_path.is_file():
            try:
                with sqlite3.connect(str(self._control_db_path), timeout=5.0) as conn:
                    tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                    if "inference_service_members" in tables:
                        ph = ",".join("?" for _ in clean_sids)
                        for row in conn.execute(
                            f"SELECT DISTINCT node_id FROM inference_service_members WHERE service_id IN ({ph})",
                            tuple(clean_sids),
                        ).fetchall():
                            if row[0]:
                                member_nodes.add(str(row[0]).strip())
            except Exception:
                pass
        return member_nodes

    def _select_preflight_files(
        self,
        *,
        scope: MirrorExportScope,
        selected_exps: list[Any],
        runs: list[Any],
        cluster_state: Mapping[str, Any],
        study_ids: list[str] | tuple[str, ...] = (),
    ) -> list[Path]:
        domains = scope.effective_domains()
        if "preflight" not in domains or scope.sensitivity_mode == "redacted":
            return []
        pf_dir = self._artifact_root / "_preflight"
        if not pf_dir.is_dir():
            return []

        known_nodes, repo_online_ids = self._known_node_identities_and_online()
        allowed_node_ids: set[str] | None = None
        strict_node_filter = False

        if scope.node_ids:
            allowed_node_ids = {str(n).strip() for n in scope.node_ids if str(n).strip()}
            strict_node_filter = True
        elif scope.mode in ("experiments", "studies") or scope.experiment_ids or scope.study_ids:
            exp_nodes: set[str] = set()
            service_ids: set[str] = set()
            get_plan = getattr(self._repo, "get_latest_plan", None)
            if callable(get_plan):
                for exp in selected_exps:
                    try:
                        plan = get_plan(exp.experiment_id)
                    except Exception:
                        plan = None
                    if plan is not None:
                        for st in getattr(plan, "stages", ()) or ():
                            if hasattr(st, "effective_node_ids"):
                                exp_nodes.update(str(n) for n in st.effective_node_ids() if n)
                            elif getattr(st, "node_id", ""):
                                exp_nodes.add(str(st.node_id))
                            sid = str(getattr(st, "service_id", "") or "").strip()
                            if sid:
                                service_ids.add(sid)
            eff_study_ids = [str(s).strip() for s in (study_ids or scope.study_ids or ()) if str(s).strip()]
            if eff_study_ids and self._control_db_path.is_file():
                try:
                    with sqlite3.connect(str(self._control_db_path), timeout=5.0) as conn:
                        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                        if "study_arms" in tables:
                            ph = ",".join("?" for _ in eff_study_ids)
                            for row in conn.execute(
                                f"SELECT DISTINCT service_id FROM study_arms WHERE study_id IN ({ph}) AND service_id IS NOT NULL AND TRIM(service_id) != ''",
                                tuple(eff_study_ids),
                            ).fetchall():
                                service_ids.add(str(row[0]).strip())
                except Exception:
                    pass
            if service_ids:
                exp_nodes.update(self._resolve_service_member_nodes(service_ids))
            list_stages = getattr(self._repo, "list_run_stages", None)
            if callable(list_stages):
                for run in runs:
                    try:
                        for rs in list_stages(run.run_id):
                            rnid = str(getattr(rs, "node_id", "") or "").strip()
                            if rnid:
                                exp_nodes.add(rnid)
                    except Exception:
                        pass
            if exp_nodes or scope.mode in ("experiments", "studies"):
                allowed_node_ids = exp_nodes
                strict_node_filter = scope.mode in ("experiments", "studies")
        elif not scope.include_offline_nodes:
            cs_nodes = cluster_state.get("nodes")
            if isinstance(cs_nodes, list):
                allowed_node_ids = {
                    str(n.get("node_id") or "")
                    for n in cs_nodes
                    if isinstance(n, Mapping) and n.get("node_id")
                }
            elif known_nodes:
                allowed_node_ids = repo_online_ids

        allowed_sanitized = {
            sanitize_preflight_token(n, fallback="node") for n in (allowed_node_ids or ())
        }
        by_group: dict[str, list[tuple[int, str, Path]]] = {}
        for entry in pf_dir.iterdir():
            try:
                if not entry.is_file():
                    continue
                st_info = entry.stat()
            except OSError:
                continue
            attr = attribute_preflight_filename(entry.name, known_nodes)
            if attr is None:
                continue
            if allowed_node_ids is not None:
                matches = (
                    (attr.matched_node_id is not None and attr.matched_node_id in allowed_node_ids)
                    or attr.group_key in allowed_node_ids
                    or attr.group_key in allowed_sanitized
                )
                if strict_node_filter:
                    if not matches:
                        continue
                elif (attr.matched_node_id is not None or attr.is_pf_format) and known_nodes and not matches:
                    continue
            by_group.setdefault(attr.group_key, []).append((int(st_info.st_mtime_ns), entry.name, entry))

        selected: list[Path] = []
        for candidates in by_group.values():
            candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
            selected.extend(item[2] for item in candidates[: self._preflight_keep_per_node])
        selected.sort(key=lambda p: p.name)
        return selected

    def _resolve_metrics_bounds(self, scope: MirrorExportScope) -> tuple[int, int]:
        now_ns = time.time_ns()
        until_ns = int(scope.metrics_until_ns) if scope.metrics_until_ns is not None else now_ns
        if scope.metrics_since_ns is not None:
            since_ns = int(scope.metrics_since_ns)
        else:
            since_ns = _parse_window_ns(scope.metrics_window, until_ns)
        return since_ns, until_ns

    def _filter_cluster_state(
        self, cluster_state: Mapping[str, Any], scope: MirrorExportScope
    ) -> dict[str, Any]:
        state = dict(cluster_state)
        services = [dict(s) for s in (state.get("services") or []) if isinstance(s, Mapping)]
        if not scope.include_stale_services:
            services = [
                s
                for s in services
                if str(s.get("status") or "active").strip().lower() not in ("stale", "archived")
            ]
        member_node_ids = {
            str(m.get("node_id") or "")
            for s in services
            for m in (s.get("members") or [])
            if isinstance(m, Mapping) and m.get("node_id")
        }
        nodes = [dict(n) for n in (state.get("nodes") or []) if isinstance(n, Mapping)]
        if not scope.include_offline_nodes:
            nodes = [
                n
                for n in nodes
                if str(n.get("status") or "").strip().lower() == "online"
                or str(n.get("node_id") or "") in member_node_ids
            ]
        keep_nodes = {str(n.get("node_id") or "") for n in nodes}
        for s in services:
            if isinstance(s.get("members"), list):
                s["members"] = [
                    m for m in s["members"]
                    if not isinstance(m, Mapping) or not m.get("node_id") or str(m.get("node_id")) in keep_nodes
                ]
        state["nodes"] = nodes
        state["services"] = services
        state["service_members"] = [
            m for m in (state.get("service_members") or [])
            if isinstance(m, Mapping) and (not m.get("node_id") or str(m.get("node_id")) in keep_nodes)
        ]
        state["node_runtime_snapshots"] = [
            r for r in (state.get("node_runtime_snapshots") or [])
            if isinstance(r, Mapping) and str(r.get("node_id") or "") in keep_nodes
        ]
        state["node_topologies"] = [
            t for t in (state.get("node_topologies") or [])
            if isinstance(t, Mapping) and str(t.get("node_id") or "") in keep_nodes
        ]
        global_topology = dict(state.get("global_topology") or {})
        if isinstance(global_topology.get("instances"), list):
            global_topology["instances"] = [
                i for i in global_topology["instances"]
                if isinstance(i, Mapping)
                and is_conforming_topology_instance(i)
                and (not i.get("node_id") or str(i.get("node_id")) in keep_nodes)
            ]
        if isinstance(global_topology.get("nodes"), list):
            global_topology["nodes"] = [
                n for n in global_topology["nodes"]
                if str(n.get("node_id") if isinstance(n, Mapping) else n) in keep_nodes
            ]
        global_topology["node_count"] = len(nodes)
        global_topology["service_count"] = len(services)
        global_topology["member_count"] = len(state["service_members"])
        state["global_topology"] = global_topology
        return state

    def _sanitize_telemetry_record(
        self,
        row: Mapping[str, Any],
        *,
        scope: MirrorExportScope,
        anonymizer: DeterministicAnonymizer | None,
        label: str,
    ) -> dict[str, Any]:
        clean = sanitize_telemetry_row(row, anonymizer=anonymizer)
        if not scope.auto_redact:
            hits = scan_text_for_secrets(json.dumps(clean, ensure_ascii=False, default=str))
            if hits:
                raise SecretLeakBlockedError(
                    f"Secret leak detected in {label} (auto_redact=false): {', '.join(hits)}",
                    hits=tuple(hits),
                )
        return clean

    def _select_experiments_and_runs(
        self,
        scope: MirrorExportScope,
    ) -> tuple[list[Any], list[Any], list[str]]:
        if not scope.include_experiments or scope.mode == "cluster_metrics_only":
            return [], [], []

        study_exp_ids: set[str] = set()
        matched_study_ids: list[str] = []
        if scope.study_ids and self._control_db_path.is_file():
            conn = sqlite3.connect(str(self._control_db_path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            try:
                tables = {str(r["name"]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                if "studies" in tables:
                    ph = ",".join("?" for _ in scope.study_ids)
                    matched_study_ids = [
                        str(r["study_id"])
                        for r in conn.execute(
                            f"SELECT study_id FROM studies WHERE study_id IN ({ph})",
                            tuple(scope.study_ids),
                        ).fetchall()
                    ]
                    if "study_arms" in tables and matched_study_ids:
                        ph2 = ",".join("?" for _ in matched_study_ids)
                        for r in conn.execute(
                            f"SELECT DISTINCT experiment_id FROM study_arms WHERE study_id IN ({ph2}) AND experiment_id IS NOT NULL",
                            tuple(matched_study_ids),
                        ).fetchall():
                            if r["experiment_id"]:
                                study_exp_ids.add(str(r["experiment_id"]))
                        if "runs" in tables:
                            for r in conn.execute(
                                f"SELECT DISTINCT r.experiment_id FROM study_arms a JOIN runs r ON r.run_id = a.backfill_run_id WHERE a.study_id IN ({ph2}) AND a.backfill_run_id IS NOT NULL",
                                tuple(matched_study_ids),
                            ).fetchall():
                                if r["experiment_id"]:
                                    study_exp_ids.add(str(r["experiment_id"]))
                        if "study_arm_runs" in tables and "runs" in tables:
                            for r in conn.execute(
                                f"SELECT DISTINCT r.experiment_id FROM study_arm_runs sar JOIN study_arms a ON a.arm_id = sar.arm_id JOIN runs r ON r.run_id = sar.run_id WHERE a.study_id IN ({ph2})",
                                tuple(matched_study_ids),
                            ).fetchall():
                                if r["experiment_id"]:
                                    study_exp_ids.add(str(r["experiment_id"]))
            finally:
                conn.close()

        origin_filter = None if (not scope.origin or scope.origin == "all") else scope.origin
        all_exps = self._repo.list_experiments(origin=origin_filter)
        excluded = set(scope.exclude_experiment_ids or ())
        explicit_ids = set(scope.experiment_ids or ()) | study_exp_ids
        has_explicit_scope = (
            scope.mode in ("studies", "experiments")
            or bool(scope.experiment_ids)
            or bool(scope.study_ids)
        )
        status_set = {s.upper() for s in (scope.statuses or ()) if s}

        since_iso = scope.since
        if not since_iso and scope.mode == "recent_or_all" and scope.recent_days is not None and not explicit_ids:
            since_iso = (datetime.now(timezone.utc) - timedelta(days=int(scope.recent_days))).isoformat(timespec="seconds")

        selected_exps: list[Any] = []
        for exp in all_exps:
            if exp.experiment_id in excluded:
                continue
            if has_explicit_scope and exp.experiment_id not in explicit_ids:
                continue
            if status_set and exp.status.value.upper() not in status_set:
                continue
            if since_iso and exp.created_at and exp.created_at < since_iso:
                continue
            if scope.until and exp.created_at and exp.created_at > scope.until:
                continue
            selected_exps.append(exp)

        exp_ids = tuple(e.experiment_id for e in selected_exps)
        runs = self._repo.list_runs(experiment_ids=exp_ids) if exp_ids else []
        if scope.node_ids and runs:
            matched_run_ids = self._repo.list_run_ids_by_nodes(
                tuple(r.run_id for r in runs), tuple(scope.node_ids)
            )
            runs = [r for r in runs if r.run_id in matched_run_ids]
            keep_exp_ids = {r.experiment_id for r in runs}
            selected_exps = [e for e in selected_exps if e.experiment_id in keep_exp_ids]

        # Also include studies linked to selected experiments if mode != studies
        if not matched_study_ids and selected_exps and self._control_db_path.is_file():
            conn = sqlite3.connect(str(self._control_db_path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            try:
                tables = {str(r["name"]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                if "study_arms" in tables:
                    ph = ",".join("?" for _ in selected_exps)
                    matched_study_ids = [
                        str(r["study_id"])
                        for r in conn.execute(
                            f"SELECT DISTINCT study_id FROM study_arms WHERE experiment_id IN ({ph})",
                            tuple(e.experiment_id for e in selected_exps),
                        ).fetchall()
                    ]
            finally:
                conn.close()

        return selected_exps, runs, sorted(set(matched_study_ids))

    def _sample_table_compressed_bytes(
        self,
        tconn: sqlite3.Connection,
        *,
        table: str,
        where_clause: str,
        params: tuple[Any, ...],
        total_count: int,
        anonymizer: DeterministicAnonymizer | None = None,
    ) -> tuple[int, list[dict[str, Any]]]:
        if total_count <= 0:
            return 0, []
        cur = tconn.execute(
            f"SELECT * FROM {table} WHERE {where_clause} LIMIT ?",
            (*params, _PREVIEW_SAMPLE_LIMIT),
        )
        rows = [sanitize_telemetry_row(dict(r), anonymizer=anonymizer) for r in cur.fetchall()]
        if not rows:
            return 0, []
        payload = ("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n").encode("utf-8")
        gz_len = len(gzip.compress(payload, compresslevel=3))
        # Subtract ~24B gzip header/trailer before scaling so small & large tables stay accurate.
        body_len = max(1, gz_len - 24)
        est = int(body_len * (total_count / len(rows))) + 24
        return est, rows

    def preview_export(self, scope: MirrorExportScope) -> MirrorPreviewResult:
        """Accurate sampling-based dry_run preview (counts + gzip-sampled empirical bytes)."""
        domains = scope.effective_domains()
        since_ns, until_ns = self._resolve_metrics_bounds(scope)
        selected_exps, runs, study_ids = self._select_experiments_and_runs(scope)

        cluster_state: dict[str, Any] = {}
        anonymizer: DeterministicAnonymizer | None = None
        if "cluster_state" in domains or "metrics" in domains:
            raw_state = collect_cluster_state_payload(self._control_db_path, self._telemetry_db_path)
            cluster_state = self._filter_cluster_state(raw_state, scope)
            if scope.sensitivity_mode == "redacted":
                anonymizer = DeterministicAnonymizer(
                    node_ids=[str(n.get("node_id") or "") for n in (cluster_state.get("nodes") or [])],
                    ips=[str(n.get("host_ip") or "") for n in (cluster_state.get("nodes") or [])],
                )
                cluster_state = anonymizer.apply(cluster_state)

        node_count = len(cluster_state.get("nodes") or ())
        service_count = len(cluster_state.get("services") or ())
        instance_count = len(cluster_state.get("service_members") or ())
        if not cluster_state and self._control_db_path.is_file():
            conn = sqlite3.connect(str(self._control_db_path), timeout=30.0)
            try:
                tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                if "nodes" in tables:
                    node_count = int(conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0])
                if "inference_services" in tables:
                    service_count = int(conn.execute("SELECT COUNT(*) FROM inference_services").fetchone()[0])
                if "inference_service_members" in tables:
                    instance_count = int(conn.execute("SELECT COUNT(*) FROM inference_service_members").fetchone()[0])
            finally:
                conn.close()

        est_bytes = 0
        file_count = 2  # header.json + manifest.json

        # 1. Measure actual compressed cluster_state JSON size
        if "cluster_state" in domains:
            for fname, key in (
                ("nodes.json", "nodes"),
                ("node_runtime_snapshots.json", "node_runtime_snapshots"),
                ("services.json", "services"),
                ("node_topologies.json", "node_topologies"),
                ("global_topology.json", "global_topology"),
                ("topology_changes.json", "topology_changes"),
            ):
                raw_json = json.dumps(
                    cluster_state.get(key, [] if fname != "global_topology.json" else {}),
                    ensure_ascii=False,
                    indent=2,
                ).encode("utf-8")
                est_bytes += len(gzip.compress(raw_json, compresslevel=3))
                file_count += 1

        # 2. Sample telemetry tables + wide-table fan-out
        raw_count = 0
        rollup_count = 0
        progress_count = 0
        event_count = 0
        wide_rows = 0
        if "metrics" in domains:
            est_bytes += len(
                gzip.compress(
                    json.dumps(WIDE_SCHEMA_DOC, ensure_ascii=False, indent=2).encode("utf-8"),
                    compresslevel=3,
                )
            )
            file_count += 1
            if self._telemetry_db_path and self._telemetry_db_path.is_file():
                tconn = sqlite3.connect(str(self._telemetry_db_path), timeout=30.0)
                tconn.row_factory = sqlite3.Row
                try:
                    tables = {
                        str(r["name"])
                        for r in tconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                    }
                    if "node_telemetry_raw" in tables:
                        raw_count = int(
                            tconn.execute(
                                "SELECT COUNT(*) FROM node_telemetry_raw WHERE ts_ns >= ? AND ts_ns <= ?",
                                (since_ns, until_ns),
                            ).fetchone()[0]
                        )
                    if "node_telemetry_rollup" in tables:
                        rollup_count = int(
                            tconn.execute(
                                "SELECT COUNT(*) FROM node_telemetry_rollup WHERE bucket_ts_ns >= ? AND bucket_ts_ns <= ?",
                                (since_ns, until_ns),
                            ).fetchone()[0]
                        )
                    if "run_progress_samples" in tables:
                        progress_count = int(
                            tconn.execute(
                                "SELECT COUNT(*) FROM run_progress_samples WHERE ts_ns >= ? AND ts_ns <= ?",
                                (since_ns, until_ns),
                            ).fetchone()[0]
                        )
                    if "observability_events" in tables:
                        event_count = int(
                            tconn.execute(
                                "SELECT COUNT(*) FROM observability_events WHERE ts_ns >= ? AND ts_ns <= ?",
                                (since_ns, until_ns),
                            ).fetchone()[0]
                        )

                    # Compute exact wide-table fan-out per node
                    member_counts_by_node: dict[str, int] = {}
                    for m in (cluster_state.get("service_members") or ()):
                        if isinstance(m, Mapping) and m.get("node_id"):
                            nid = str(m["node_id"])
                            member_counts_by_node[nid] = member_counts_by_node.get(nid, 0) + 1
                    if raw_count > 0 and "node_telemetry_raw" in tables:
                        for grp in tconn.execute(
                            "SELECT node_id, COUNT(*) AS cnt FROM node_telemetry_raw WHERE ts_ns >= ? AND ts_ns <= ? GROUP BY node_id",
                            (since_ns, until_ns),
                        ).fetchall():
                            nid = str(grp["node_id"] or "")
                            wide_rows += int(grp["cnt"]) * max(1, member_counts_by_node.get(nid, 1))

                    # Empirical gzip-sampled size per telemetry table
                    prog_sample_by_run: dict[str, list[dict[str, Any]]] = {}
                    if progress_count > 0 and "run_progress_samples" in tables:
                        prog_est, prog_rows = self._sample_table_compressed_bytes(
                            tconn,
                            table="run_progress_samples",
                            where_clause="ts_ns >= ? AND ts_ns <= ?",
                            params=(since_ns, until_ns),
                            total_count=progress_count,
                            anonymizer=anonymizer,
                        )
                        for pr in prog_rows:
                            prog_sample_by_run.setdefault(str(pr.get("run_id") or ""), []).append(pr)
                        if scope.profile != "lightweight":
                            est_bytes += prog_est
                            file_count += 1

                    if raw_count > 0 and "node_telemetry_raw" in tables:
                        raw_est, raw_rows = self._sample_table_compressed_bytes(
                            tconn,
                            table="node_telemetry_raw",
                            where_clause="ts_ns >= ? AND ts_ns <= ?",
                            params=(since_ns, until_ns),
                            total_count=raw_count,
                            anonymizer=anonymizer,
                        )
                        # summary CSV (compressed inside outer tar.gz)
                        est_bytes += max(256, int(max(1, instance_count) * 160 * 0.35))
                        file_count += 1
                        if scope.profile != "lightweight":
                            est_bytes += raw_est
                            file_count += 1
                            if scope.include_instance_wide_table and raw_rows:
                                with tempfile.TemporaryDirectory(prefix="inferbench_preview_wide_") as tmp_dir:
                                    sample_wide_gz = Path(tmp_dir) / "sample_wide.jsonl.gz"
                                    sample_summary = Path(tmp_dir) / "sample_summary.csv"
                                    _, sample_wide_rows = materialize_instance_metrics_stream(
                                        iter(raw_rows),
                                        service_members=cluster_state.get("service_members") or (),
                                        run_progress_by_run=prog_sample_by_run,
                                        wide_gz_path=sample_wide_gz,
                                        summary_csv_path=sample_summary,
                                        max_rate_gap_sec=scope.max_rate_gap_sec,
                                    )
                                    if sample_wide_gz.is_file() and sample_wide_rows > 0:
                                        gz_sz = sample_wide_gz.stat().st_size
                                        body_sz = max(1, gz_sz - 24)
                                        est_bytes += int(body_sz * (max(wide_rows, sample_wide_rows) / sample_wide_rows)) + 24
                                        file_count += 1

                    if rollup_count > 0 and "node_telemetry_rollup" in tables:
                        rollup_est, _ = self._sample_table_compressed_bytes(
                            tconn,
                            table="node_telemetry_rollup",
                            where_clause="bucket_ts_ns >= ? AND bucket_ts_ns <= ?",
                            params=(since_ns, until_ns),
                            total_count=rollup_count,
                            anonymizer=anonymizer,
                        )
                        est_bytes += rollup_est
                        file_count += 1

                    if event_count > 0 and "observability_events" in tables and scope.profile != "lightweight":
                        ev_est, _ = self._sample_table_compressed_bytes(
                            tconn,
                            table="observability_events",
                            where_clause="ts_ns >= ? AND ts_ns <= ?",
                            params=(since_ns, until_ns),
                            total_count=event_count,
                            anonymizer=anonymizer,
                        )
                        est_bytes += ev_est
                        file_count += 1
                finally:
                    tconn.close()

        # 3. Experiments, runs, and extension-aware artifact sizes (respecting sensitivity_mode)
        if "experiments" in domains and selected_exps:
            est_bytes += len(selected_exps) * 1024 + len(runs) * 2048
            file_count += len(selected_exps) + len(runs) * 2
            for run in runs:
                rdir = Path(run.artifact_dir) if run.artifact_dir else None
                if rdir and rdir.is_dir():
                    for f in rdir.rglob("*"):
                        if not f.is_file():
                            continue
                        if scope.sensitivity_mode == "redacted" and f.suffix.lower() in (".gz", ".tgz", ".zip", ".tar"):
                            continue
                        try:
                            sz = f.stat().st_size
                        except OSError:
                            continue
                        est_bytes += _estimate_artifact_compressed_bytes(f, sz)
                        file_count += 1

        # 4. Studies metadata
        if "studies" in domains and study_ids:
            est_bytes += len(study_ids) * 2048
            file_count += len(study_ids)

        # 5. Preflight archives (node-scoped + latest-N per node, skipped in redacted mode)
        selected_preflights = self._select_preflight_files(
            scope=scope,
            selected_exps=selected_exps,
            runs=runs,
            cluster_state=cluster_state,
            study_ids=study_ids,
        )
        preflight_count = len(selected_preflights)
        preflight_bytes = 0
        for f in selected_preflights:
            file_count += 1
            try:
                preflight_bytes += f.stat().st_size
            except OSError:
                pass
        est_bytes += preflight_bytes

        # 6. Tar header & manifest framing overhead
        est_bytes += file_count * 160 + 2048
        est_sec = max(0.2, est_bytes / (25.0 * 1024 * 1024))
        instance_metric_rows = (
            wide_rows
            if (scope.include_instance_wide_table and scope.profile != "lightweight" and wide_rows > 0)
            else instance_count
        )

        return MirrorPreviewResult(
            schema_version=MIRROR_SCHEMA_VERSION,
            profile=scope.profile,
            domains=domains,
            counts={
                "nodes": node_count,
                "services": service_count,
                "instances": instance_count,
                "instance_metric_rows": instance_metric_rows,
                "telemetry_raw_rows": raw_count,
                "telemetry_rollup_rows": rollup_count,
                "run_progress_rows": progress_count,
                "observability_events": event_count,
                "experiments": len(selected_exps),
                "runs": len(runs),
                "studies": len(study_ids),
                "preflight_files": preflight_count,
            },
            estimated_bytes=max(1024, est_bytes),
            estimated_duration_sec=est_sec,
            matched_experiments=tuple(
                {
                    "experiment_id": e.experiment_id,
                    "name": e.name,
                    "status": e.status.value,
                    "origin": e.origin,
                    "created_at": e.created_at,
                }
                for e in selected_exps[:100]
            ),
            matched_studies=tuple({"study_id": sid} for sid in study_ids[:100]),
        )

    def export_to_tar(
        self,
        scope: MirrorExportScope,
        *,
        output_dir: Path,
        export_id: str | None = None,
        progress_cb: Callable[[int, str], None] | None = None,
    ) -> tuple[Path, dict[str, Any]]:
        """Stream inferbench.mirror.v2 archive to disk with Header-First + Trailing Manifest."""
        exp_id = export_id or f"MIR-{uuid.uuid4().hex[:10].upper()}"
        generated_at = _utc_now_iso()
        domains = scope.effective_domains()
        since_ns, until_ns = self._resolve_metrics_bounds(scope)

        last_pct = 0

        def _notify(pct: int, label: str) -> None:
            nonlocal last_pct
            clamped = max(last_pct, min(100, int(pct)))
            last_pct = clamped
            if progress_cb:
                progress_cb(clamped, label)

        def _range_notifier(start_pct: float, end_pct: float) -> Callable[[float, str], None]:
            span = max(0.0, float(end_pct) - float(start_pct))

            def _sub(frac: float, label: str) -> None:
                f = max(0.0, min(1.0, float(frac)))
                _notify(int(round(start_pct + span * f)), label)

            return _sub

        _notify(3, "筛选导出范围与元数据")
        selected_exps, runs, study_ids = self._select_experiments_and_runs(scope)
        cluster_state = (
            collect_cluster_state_payload(self._control_db_path, self._telemetry_db_path)
            if "cluster_state" in domains or "metrics" in domains
            else {}
        )
        anonymizer: DeterministicAnonymizer | None = None
        if cluster_state:
            cluster_state = self._filter_cluster_state(cluster_state, scope)
            if scope.sensitivity_mode == "redacted":
                anonymizer = DeterministicAnonymizer(
                    node_ids=[str(n.get("node_id") or "") for n in (cluster_state.get("nodes") or [])],
                    ips=[str(n.get("host_ip") or "") for n in (cluster_state.get("nodes") or [])],
                )
                cluster_state = anonymizer.apply(cluster_state)

        preflight_files = self._select_preflight_files(
            scope=scope,
            selected_exps=selected_exps,
            runs=runs,
            cluster_state=cluster_state,
            study_ids=study_ids,
        )

        # Allocate continuous progress bands across active domains over [10%, 95%]
        domain_weights: list[tuple[str, float]] = []
        if "cluster_state" in domains:
            domain_weights.append(("cluster_state", 8.0))
        if "metrics" in domains:
            domain_weights.append(("metrics", 55.0))
        if "experiments" in domains and selected_exps:
            domain_weights.append(("experiments", 22.0))
        if "studies" in domains and study_ids:
            domain_weights.append(("studies", 6.0))
        if "preflight" in domains and preflight_files:
            domain_weights.append(("preflight", 9.0))
        total_weight = sum(w for _, w in domain_weights) or 1.0
        domain_ranges: dict[str, tuple[float, float]] = {}
        cursor = 10.0
        for dname, w in domain_weights:
            nxt = cursor + (85.0 * (w / total_weight))
            domain_ranges[dname] = (cursor, nxt)
            cursor = nxt

        _notify(8, "初始化镜像归档与头部清单")
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        ts_slug = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        archive_path = output_dir / f"inferbench_mirror_{ts_slug}_{exp_id[-8:].lower()}.tar.gz"
        tmp_archive = output_dir / f".tmp_{archive_path.name}"

        manifest_files: list[dict[str, Any]] = []
        total_uncompressed = 0

        def _add_bytes(tar: tarfile.TarFile, arcname: str, data: bytes) -> str:
            nonlocal total_uncompressed
            digest = hashlib.sha256(data).hexdigest()
            info = tarfile.TarInfo(name=arcname)
            info.size = len(data)
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(data))
            if arcname != "manifest.json":
                manifest_files.append({"path": arcname, "size": len(data), "sha256": digest})
                total_uncompressed += len(data)
            return digest

        def _add_file_streaming(
            tar: tarfile.TarFile,
            arcname: str,
            src_path: Path,
            on_file_progress: Callable[[float], None] | None = None,
        ) -> str:
            nonlocal total_uncompressed
            size = src_path.stat().st_size
            if size <= _LARGE_FILE_THRESHOLD and src_path.suffix.lower() in _TEXT_EXTS:
                raw_text = src_path.read_text(encoding="utf-8", errors="replace")
                cleaned = _sanitize_text(raw_text, auto_redact=scope.auto_redact, source_label=arcname)
                digest = _add_bytes(tar, arcname, cleaned.encode("utf-8"))
                if on_file_progress is not None:
                    on_file_progress(1.0)
                return digest
            track_chunks = on_file_progress is not None and size > _CHUNK_BYTES
            digest, byte_len = _sha256_file_chunked(
                src_path,
                on_chunk=(lambda done, tot: on_file_progress(0.45 * (done / max(1, tot)))) if track_chunks else None,
            )
            info = tarfile.TarInfo(name=arcname)
            info.size = byte_len
            info.mtime = int(time.time())
            with src_path.open("rb") as fh:
                if track_chunks and on_file_progress is not None:
                    reader = _ProgressFileReader(
                        fh,
                        byte_len,
                        lambda done, tot: on_file_progress(0.45 + 0.55 * (done / max(1, tot))),
                    )
                    tar.addfile(info, reader)  # type: ignore[arg-type]
                else:
                    tar.addfile(info, fh)
            manifest_files.append({"path": arcname, "size": byte_len, "sha256": digest})
            total_uncompressed += byte_len
            if on_file_progress is not None:
                on_file_progress(1.0)
            return digest

        with tempfile.TemporaryDirectory(prefix="inferbench_mirror_work_") as work_str:
            work_dir = Path(work_str)
            header_counts: dict[str, int] = {
                "nodes": len(cluster_state.get("nodes") or ()),
                "services": len(cluster_state.get("services") or ()),
                "instances": len(cluster_state.get("service_members") or ()),
                "experiments": len(selected_exps),
                "runs": len(runs),
                "studies": len(study_ids),
                "preflight_files": len(preflight_files),
            }
            header_obj = {
                "schema_version": MIRROR_SCHEMA_VERSION,
                "export_id": exp_id,
                "bundle_label": scope.bundle_label or f"mirror-{ts_slug}",
                "profile": scope.profile,
                "domains": list(domains),
                "counts": header_counts,
                "source_meta": {
                    "inferbench_version": __version__,
                    "sensitivity_mode": scope.sensitivity_mode,
                    "metrics_since_ns": since_ns,
                    "metrics_until_ns": until_ns,
                    "metrics_granularity": scope.metrics_granularity,
                },
                "generated_at": generated_at,
                "scope": scope.to_dict(),
            }
            header_bytes = _sanitize_json_bytes(
                header_obj, auto_redact=scope.auto_redact, source_label="header.json"
            )

            try:
                with tarfile.open(tmp_archive, mode="w:gz", compresslevel=3) as tar:
                    # 1. Header-First entry
                    header_sha256 = _add_bytes(tar, "header.json", header_bytes)

                    # 2. Domain 1: cluster_state/
                    if "cluster_state" in domains:
                        cs_notify = _range_notifier(*domain_ranges["cluster_state"])
                        cs_items = (
                            ("nodes.json", "nodes"),
                            ("node_runtime_snapshots.json", "node_runtime_snapshots"),
                            ("services.json", "services"),
                            ("node_topologies.json", "node_topologies"),
                            ("global_topology.json", "global_topology"),
                            ("topology_changes.json", "topology_changes"),
                        )
                        cs_notify(0.0, "打包实时集群态势与拓扑")
                        for idx, (fname, key) in enumerate(cs_items, start=1):
                            data = _sanitize_json_bytes(
                                cluster_state.get(key, [] if fname != "global_topology.json" else {}),
                                auto_redact=scope.auto_redact,
                                source_label=f"cluster_state/{fname}",
                            )
                            _add_bytes(tar, f"cluster_state/{fname}", data)
                            cs_notify(idx / len(cs_items), "打包实时集群态势与拓扑")

                    # 3. Domain 2: metrics/
                    if "metrics" in domains:
                        m_notify = _range_notifier(*domain_ranges["metrics"])
                        m_notify(0.0, "流式物化分实例高维指标与宽表")
                        self._export_metrics_domain(
                            tar,
                            scope=scope,
                            work_dir=work_dir,
                            cluster_state=cluster_state,
                            anonymizer=anonymizer,
                            since_ns=since_ns,
                            until_ns=until_ns,
                            add_bytes=_add_bytes,
                            add_file_streaming=_add_file_streaming,
                            sub_notify=m_notify,
                        )
                        m_notify(1.0, "分实例指标与宽表打包完成")

                    # 4. Domain 3a: experiments/
                    if "experiments" in domains and selected_exps:
                        exp_notify = _range_notifier(*domain_ranges["experiments"])
                        exp_notify(0.0, "打包实验计划与运行制品")
                        runs_by_exp: dict[str, list[Any]] = {}
                        for r in runs:
                            runs_by_exp.setdefault(r.experiment_id, []).append(r)
                        total_units = max(1, len(selected_exps) + len(runs))
                        done_units = 0
                        for exp_idx, exp in enumerate(selected_exps, start=1):
                            plan = self._repo.get_latest_plan(exp.experiment_id)
                            exp_payload = {
                                "experiment": exp.to_dict(),
                                "plan": plan.to_dict() if plan else None,
                            }
                            if anonymizer is not None:
                                exp_payload = anonymizer.apply(exp_payload)
                            _add_bytes(
                                tar,
                                f"experiments/{exp.experiment_id}/experiment.json",
                                _sanitize_json_bytes(
                                    exp_payload,
                                    auto_redact=scope.auto_redact,
                                    source_label=f"experiments/{exp.experiment_id}/experiment.json",
                                ),
                            )
                            done_units += 1
                            exp_notify(
                                done_units / total_units,
                                f"打包实验与运行制品 ({exp_idx}/{len(selected_exps)})",
                            )
                            for run in runs_by_exp.get(exp.experiment_id, ()):
                                stage_objs = list(self._repo.list_run_stages(run.run_id))
                                stages = [s.to_dict() for s in stage_objs]
                                run_payload = {"run": run.to_dict(), "stages": stages}
                                if anonymizer is not None:
                                    run_payload = anonymizer.apply(run_payload)
                                _add_bytes(
                                    tar,
                                    f"experiments/{exp.experiment_id}/runs/{run.run_id}/run.json",
                                    _sanitize_json_bytes(
                                        run_payload,
                                        auto_redact=scope.auto_redact,
                                        source_label=f"experiments/{exp.experiment_id}/runs/{run.run_id}/run.json",
                                    ),
                                )
                                rdir = Path(run.artifact_dir) if run.artifact_dir else None
                                has_env_snapshot = False
                                if rdir and rdir.is_dir():
                                    run_files = [f for f in sorted(rdir.rglob("*")) if f.is_file()]
                                    for f_idx, f in enumerate(run_files):
                                        rel = f.relative_to(rdir).as_posix()
                                        if rel == "run.json":
                                            continue
                                        if rel == ENV_SNAPSHOT_FILENAME:
                                            has_env_snapshot = True
                                            try:
                                                env_obj = json.loads(f.read_text(encoding="utf-8"))
                                            except (OSError, ValueError):
                                                env_obj = None
                                            if isinstance(env_obj, dict):
                                                if anonymizer is not None:
                                                    env_obj = anonymizer.apply(env_obj)
                                                _add_bytes(
                                                    tar,
                                                    f"experiments/{exp.experiment_id}/runs/{run.run_id}/{ENV_SNAPSHOT_FILENAME}",
                                                    _sanitize_json_bytes(
                                                        env_obj,
                                                        auto_redact=scope.auto_redact,
                                                        source_label=f"experiments/{exp.experiment_id}/runs/{run.run_id}/{ENV_SNAPSHOT_FILENAME}",
                                                    ),
                                                )
                                                continue
                                        if anonymizer is not None:
                                            if f.suffix.lower() in (".gz", ".tgz", ".zip", ".tar"):
                                                continue
                                            if f.suffix.lower() in _TEXT_EXTS or f.name.endswith(".json"):
                                                try:
                                                    text = anonymizer.redact_string(f.read_text(encoding="utf-8", errors="replace"))
                                                    _add_bytes(
                                                        tar,
                                                        f"experiments/{exp.experiment_id}/runs/{run.run_id}/{rel}",
                                                        _sanitize_text(text, auto_redact=scope.auto_redact, source_label=rel).encode("utf-8"),
                                                    )
                                                    continue
                                                except OSError:
                                                    pass
                                        base_frac = done_units / total_units
                                        step_frac = 1.0 / total_units
                                        file_base = base_frac + step_frac * (f_idx / max(1, len(run_files)))
                                        file_span = step_frac / max(1, len(run_files))
                                        _add_file_streaming(
                                            tar,
                                            f"experiments/{exp.experiment_id}/runs/{run.run_id}/{rel}",
                                            f,
                                            on_file_progress=lambda p, fb=file_base, fs=file_span, ei=exp_idx: exp_notify(
                                                fb + fs * p,
                                                f"打包实验与运行制品 ({ei}/{len(selected_exps)})",
                                            ),
                                        )
                                if not has_env_snapshot:
                                    fallback_env = self._synthesize_export_env_snapshot(
                                        run=run,
                                        stages=stage_objs,
                                        captured_at=generated_at,
                                    )
                                    if fallback_env is not None:
                                        if anonymizer is not None:
                                            fallback_env = anonymizer.apply(fallback_env)
                                        _add_bytes(
                                            tar,
                                            f"experiments/{exp.experiment_id}/runs/{run.run_id}/{ENV_SNAPSHOT_FILENAME}",
                                            _sanitize_json_bytes(
                                                fallback_env,
                                                auto_redact=scope.auto_redact,
                                                source_label=f"experiments/{exp.experiment_id}/runs/{run.run_id}/{ENV_SNAPSHOT_FILENAME}",
                                            ),
                                        )
                                done_units += 1
                                exp_notify(
                                    done_units / total_units,
                                    f"打包实验与运行制品 ({exp_idx}/{len(selected_exps)})",
                                )

                    # 5. Domain 3b: studies/
                    if "studies" in domains and study_ids:
                        st_notify = _range_notifier(*domain_ranges["studies"])
                        st_notify(0.0, "打包 A/B/N 对照实验元数据")
                        for idx, sid in enumerate(study_ids, start=1):
                            bundle = self._load_study_bundle(sid)
                            if bundle:
                                _add_bytes(
                                    tar,
                                    f"studies/{sid}/study_bundle.json",
                                    _sanitize_json_bytes(
                                        bundle,
                                        auto_redact=scope.auto_redact,
                                        source_label=f"studies/{sid}/study_bundle.json",
                                    ),
                                )
                                snap_card = self._compute_study_scorecard_snapshot(bundle)
                                if snap_card is not None:
                                    _add_bytes(
                                        tar,
                                        f"studies/{sid}/scorecard_snapshot.json",
                                        _sanitize_json_bytes(
                                            snap_card,
                                            auto_redact=scope.auto_redact,
                                            source_label=f"studies/{sid}/scorecard_snapshot.json",
                                        ),
                                    )
                            st_notify(idx / len(study_ids), f"打包 A/B/N 对照实验 ({idx}/{len(study_ids)})")

                    # 6. Domain 4: preflight/
                    if "preflight" in domains and preflight_files:
                        pf_notify = _range_notifier(*domain_ranges["preflight"])
                        pf_notify(0.0, "打包原始环境采集证据")
                        for idx, f in enumerate(preflight_files):
                            base_f = idx / len(preflight_files)
                            span_f = 1.0 / len(preflight_files)
                            _add_file_streaming(
                                tar,
                                f"preflight/{f.name}",
                                f,
                                on_file_progress=lambda p, bf=base_f, sf=span_f, i=idx + 1: pf_notify(
                                    bf + sf * p,
                                    f"打包原始环境采集证据 ({i}/{len(preflight_files)})",
                                ),
                            )

                    # 7. Trailing manifest.json
                    _notify(96, "生成尾部校验清单 manifest.json")
                    manifest = {
                        "schema_version": MIRROR_SCHEMA_VERSION,
                        "export_id": exp_id,
                        "generated_at": generated_at,
                        "header_sha256": header_sha256,
                        "domains": list(domains),
                        "counts": dict(header_counts),
                        "total_uncompressed_bytes": total_uncompressed,
                        "scope": scope.to_dict(),
                        "files": manifest_files,
                    }
                    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
                    _add_bytes(tar, "manifest.json", manifest_bytes)
                    _notify(98, "压缩归档并刷新落盘")

                os.replace(tmp_archive, archive_path)
            except Exception:
                if tmp_archive.exists():
                    try:
                        tmp_archive.unlink()
                    except OSError:
                        pass
                raise

        _notify(100, "镜像打包完成")
        return archive_path, manifest

    def _export_metrics_domain(
        self,
        tar: tarfile.TarFile,
        *,
        scope: MirrorExportScope,
        work_dir: Path,
        cluster_state: Mapping[str, Any],
        anonymizer: DeterministicAnonymizer | None = None,
        since_ns: int,
        until_ns: int,
        add_bytes: Callable[[tarfile.TarFile, str, bytes], str],
        add_file_streaming: Callable[..., str],
        sub_notify: Callable[[float, str], None] | None = None,
    ) -> None:
        add_bytes(
            tar,
            "metrics/schema.json",
            _sanitize_json_bytes(WIDE_SCHEMA_DOC, auto_redact=scope.auto_redact, source_label="metrics/schema.json"),
        )
        if not self._telemetry_db_path or not self._telemetry_db_path.is_file():
            return

        tconn = sqlite3.connect(str(self._telemetry_db_path), timeout=30.0)
        tconn.row_factory = sqlite3.Row
        try:
            tables = {str(r["name"]) for r in tconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

            prog_cnt = (
                int(
                    tconn.execute(
                        "SELECT COUNT(*) FROM run_progress_samples WHERE ts_ns >= ? AND ts_ns <= ?",
                        (since_ns, until_ns),
                    ).fetchone()[0]
                )
                if "run_progress_samples" in tables
                else 0
            )
            raw_cnt = (
                int(
                    tconn.execute(
                        "SELECT COUNT(*) FROM node_telemetry_raw WHERE ts_ns >= ? AND ts_ns <= ?",
                        (since_ns, until_ns),
                    ).fetchone()[0]
                )
                if "node_telemetry_raw" in tables
                else 0
            )
            rollup_cnt = (
                int(
                    tconn.execute(
                        "SELECT COUNT(*) FROM node_telemetry_rollup WHERE bucket_ts_ns >= ? AND bucket_ts_ns <= ?",
                        (since_ns, until_ns),
                    ).fetchone()[0]
                )
                if "node_telemetry_rollup" in tables
                else 0
            )
            ev_cnt = (
                int(
                    tconn.execute(
                        "SELECT COUNT(*) FROM observability_events WHERE ts_ns >= ? AND ts_ns <= ?",
                        (since_ns, until_ns),
                    ).fetchone()[0]
                )
                if ("observability_events" in tables and scope.profile != "lightweight")
                else 0
            )

            # Weight raw rows 2x when wide table materialization is active
            raw_weight = 2 if (scope.include_instance_wide_table and scope.profile != "lightweight") else 1
            total_row_work = max(1, prog_cnt + raw_cnt * raw_weight + rollup_cnt + ev_cnt)
            done_row_work = 0
            last_emit_ts = 0.0
            pending_files: list[tuple[str, Path]] = []

            def _tick_rows(delta: int, label: str, *, force: bool = False) -> None:
                nonlocal done_row_work, last_emit_ts
                done_row_work += delta
                if sub_notify is None:
                    return
                now = time.monotonic()
                if force or (done_row_work % _PROGRESS_ROW_INTERVAL == 0) or (now - last_emit_ts) >= _PROGRESS_TIME_INTERVAL_SEC:
                    last_emit_ts = now
                    sub_notify(0.80 * min(1.0, done_row_work / total_row_work), label)

            # Collect run_progress_samples grouped by run_id for wide-table join
            progress_by_run: dict[str, list[dict[str, Any]]] = {}
            if "run_progress_samples" in tables:
                prog_gz = work_dir / "run_progress_samples.jsonl.gz"
                with gzip.open(prog_gz, "wt", encoding="utf-8", compresslevel=3) as fh:
                    cur = tconn.execute(
                        "SELECT * FROM run_progress_samples WHERE ts_ns >= ? AND ts_ns <= ? ORDER BY ts_ns ASC",
                        (since_ns, until_ns),
                    )
                    for row in cur:
                        d = self._sanitize_telemetry_record(
                            dict(row),
                            scope=scope,
                            anonymizer=anonymizer,
                            label="metrics/run_progress_samples.jsonl.gz",
                        )
                        progress_by_run.setdefault(str(d["run_id"]), []).append(d)
                        if scope.profile != "lightweight":
                            fh.write(json.dumps(d, ensure_ascii=False) + "\n")
                        _tick_rows(1, "读取运行进度样本")
                if scope.profile != "lightweight":
                    pending_files.append(("metrics/run_progress_samples.jsonl.gz", prog_gz))

            # Stream node_telemetry_raw + materialize wide table & summary CSV
            if "node_telemetry_raw" in tables:
                raw_gz = work_dir / "node_telemetry_raw.jsonl.gz"
                wide_gz = work_dir / "instance_metrics_wide.jsonl.gz"
                summary_csv = work_dir / "instance_metrics_summary.csv"

                def _iter_raw_and_dump() -> Iterator[dict[str, Any]]:
                    raw_fh = (
                        gzip.open(raw_gz, "wt", encoding="utf-8", compresslevel=3)
                        if scope.profile != "lightweight"
                        else None
                    )
                    try:
                        cur = tconn.execute(
                            "SELECT * FROM node_telemetry_raw WHERE ts_ns >= ? AND ts_ns <= ? ORDER BY node_id ASC, ts_ns ASC",
                            (since_ns, until_ns),
                        )
                        for row in cur:
                            d = self._sanitize_telemetry_record(
                                dict(row),
                                scope=scope,
                                anonymizer=anonymizer,
                                label="metrics/node_telemetry_raw.jsonl.gz",
                            )
                            if raw_fh is not None:
                                raw_fh.write(json.dumps(d, ensure_ascii=False) + "\n")
                            _tick_rows(raw_weight, "流式物化分实例指标与宽表")
                            yield d
                    finally:
                        if raw_fh is not None:
                            raw_fh.close()

                materialize_instance_metrics_stream(
                    _iter_raw_and_dump(),
                    service_members=cluster_state.get("service_members") or (),
                    run_progress_by_run=progress_by_run,
                    wide_gz_path=wide_gz if (scope.include_instance_wide_table and scope.profile != "lightweight") else None,
                    summary_csv_path=summary_csv,
                    max_rate_gap_sec=scope.max_rate_gap_sec,
                )
                pending_files.append(("metrics/instance_metrics_summary.csv", summary_csv))
                if scope.profile != "lightweight":
                    pending_files.append(("metrics/node_telemetry_raw.jsonl.gz", raw_gz))
                if scope.include_instance_wide_table and wide_gz.is_file():
                    pending_files.append(("metrics/instance_metrics_wide.jsonl.gz", wide_gz))

            if "node_telemetry_rollup" in tables:
                rollup_gz = work_dir / "node_telemetry_rollup.jsonl.gz"
                with gzip.open(rollup_gz, "wt", encoding="utf-8", compresslevel=3) as fh:
                    cur = tconn.execute(
                        "SELECT * FROM node_telemetry_rollup WHERE bucket_ts_ns >= ? AND bucket_ts_ns <= ? ORDER BY node_id ASC, bucket_ts_ns ASC",
                        (since_ns, until_ns),
                    )
                    for row in cur:
                        clean = self._sanitize_telemetry_record(
                            dict(row),
                            scope=scope,
                            anonymizer=anonymizer,
                            label="metrics/node_telemetry_rollup.jsonl.gz",
                        )
                        fh.write(json.dumps(clean, ensure_ascii=False) + "\n")
                        _tick_rows(1, "导出降采样聚合指标")
                pending_files.append(("metrics/node_telemetry_rollup.jsonl.gz", rollup_gz))

            if "observability_events" in tables and scope.profile != "lightweight":
                ev_gz = work_dir / "observability_events.jsonl.gz"
                with gzip.open(ev_gz, "wt", encoding="utf-8", compresslevel=3) as fh:
                    cur = tconn.execute(
                        "SELECT * FROM observability_events WHERE ts_ns >= ? AND ts_ns <= ? ORDER BY ts_ns ASC",
                        (since_ns, until_ns),
                    )
                    for row in cur:
                        clean = self._sanitize_telemetry_record(
                            dict(row),
                            scope=scope,
                            anonymizer=anonymizer,
                            label="metrics/observability_events.jsonl.gz",
                        )
                        fh.write(json.dumps(clean, ensure_ascii=False) + "\n")
                        _tick_rows(1, "导出观测事件流")
                pending_files.append(("metrics/observability_events.jsonl.gz", ev_gz))

            # Stream generated metrics files into tar archive (0.80 -> 1.00)
            if pending_files:
                file_sizes = []
                for arcname, fpath in pending_files:
                    try:
                        sz = max(1, fpath.stat().st_size)
                    except OSError:
                        sz = 1
                    file_sizes.append((arcname, fpath, sz))
                total_file_bytes = max(1, sum(sz for _, _, sz in file_sizes))
                done_file_bytes = 0
                for arcname, fpath, sz in file_sizes:
                    base_frac = 0.80 + 0.20 * (done_file_bytes / total_file_bytes)
                    span_frac = 0.20 * (sz / total_file_bytes)
                    if sub_notify is not None:
                        sub_notify(base_frac, f"写入指标归档：{Path(arcname).name}")
                    add_file_streaming(
                        tar,
                        arcname,
                        fpath,
                        on_file_progress=(
                            (lambda p, bf=base_frac, sf=span_frac, an=Path(arcname).name: sub_notify(bf + sf * p, f"写入指标归档：{an}"))
                            if sub_notify is not None
                            else None
                        ),
                    )
                    done_file_bytes += sz
        finally:
            tconn.close()

    def _synthesize_export_env_snapshot(
        self, *, run: Any, stages: list[Any], captured_at: str
    ) -> dict[str, Any] | None:
        """Fallback synthesis of environment_snapshot.json for historical runs."""
        plan = self._repo.get_latest_plan(run.experiment_id)
        node_ids: set[str] = {
            str(s.node_id if hasattr(s, "node_id") else s.get("node_id") or "")
            for s in stages
        }
        node_ids.discard("")
        service_ids: set[str] = set()
        target_urls: list[str] = []
        models: list[str] = []
        if plan is not None:
            for st in plan.stages:
                if hasattr(st, "effective_node_ids"):
                    node_ids.update(st.effective_node_ids())
                elif getattr(st, "node_id", ""):
                    node_ids.add(str(st.node_id))
                if getattr(st, "service_id", ""):
                    service_ids.add(str(st.service_id))
                for u in getattr(st, "target_urls", ()) or ():
                    if u not in target_urls:
                        target_urls.append(str(u))
                if getattr(st, "model", "") and st.model not in models:
                    models.append(str(st.model))
        nodes_payload: list[dict[str, Any]] = []
        topos_payload: list[dict[str, Any]] = []
        services_payload: list[dict[str, Any]] = []
        get_node = getattr(self._repo, "get_node", None)
        get_topo = getattr(self._repo, "get_node_topology", None)
        for nid in sorted(node_ids):
            if callable(get_node):
                try:
                    node = get_node(nid)
                    if node is not None:
                        nodes_payload.append(node.to_dict() if hasattr(node, "to_dict") else dict(node))
                except Exception:
                    pass
            if callable(get_topo):
                try:
                    topo = get_topo(nid)
                    if isinstance(topo, dict):
                        topos_payload.append(topo)
                except Exception:
                    pass
        if self._service_repo is not None:
            seen_sids: set[str] = set()
            get_service = getattr(self._service_repo, "get_service", None)
            if callable(get_service):
                for sid in sorted(service_ids):
                    try:
                        svc = get_service(sid)
                        if svc is not None:
                            services_payload.append(svc.to_dict() if hasattr(svc, "to_dict") else dict(svc))
                            seen_sids.add(str(getattr(svc, "service_id", "")))
                    except Exception:
                        pass
            list_services = getattr(self._service_repo, "list_services", None)
            if callable(list_services) and (node_ids or target_urls):
                target_url_set = {u.rstrip("/") for u in target_urls if u}
                try:
                    for svc in list_services():
                        sid = str(getattr(svc, "service_id", "") or "")
                        if not sid or sid in seen_sids:
                            continue
                        member_nodes = set(svc.member_node_ids()) if hasattr(svc, "member_node_ids") else set()
                        entry_urls = (
                            {str(u).rstrip("/") for u in svc.effective_entry_urls()}
                            if hasattr(svc, "effective_entry_urls")
                            else set()
                        )
                        if (node_ids and member_nodes & node_ids) or (target_url_set and entry_urls & target_url_set):
                            services_payload.append(svc.to_dict() if hasattr(svc, "to_dict") else dict(svc))
                            seen_sids.add(sid)
                except Exception:
                    pass
        if not nodes_payload and not topos_payload and not services_payload:
            return None
        return build_environment_snapshot(
            experiment_id=run.experiment_id,
            run_id=run.run_id,
            capture_timing="at_export",
            nodes=nodes_payload,
            topologies=topos_payload,
            services=services_payload,
            plan_summary={
                "node_ids": sorted(node_ids),
                "service_ids": sorted(service_ids),
                "target_urls": target_urls,
                "models": models,
            },
            captured_at=captured_at,
        )

    def _compute_study_scorecard_snapshot(self, raw_bundle: Mapping[str, Any]) -> dict[str, Any] | None:
        try:
            from inferbench.adapters.analysis.multi_arm_comparator import MultiArmComparator
            from inferbench.adapters.storage.study_sqlite_repo import StudySqliteRepo

            srepo = StudySqliteRepo(self._repo)
            sid = str((raw_bundle.get("study") or {}).get("study_id") or "")
            if not sid:
                return None
            domain_bundle = srepo.get_study(sid)
            run_summaries: dict[str, Any] = {}
            for arm in domain_bundle.arms:
                vdet = arm.verdict_detail or {}
                rep_map = vdet.get("replicate_runs") if isinstance(vdet.get("replicate_runs"), Mapping) else {}
                arm_meta = vdet.get("summary") if isinstance(vdet.get("summary"), Mapping) else {}
                meta_keys = ("suite_checksum", "total_allocated_gpus", "hardware_class_fingerprint", "node_identity", "extra")
                for rn in domain_bundle.arm_runs_for(arm.arm_id):
                    if rn.status != "COMPLETED" or rn.run_kind not in ("primary", "retry", "backfill"):
                        continue
                    rep = rep_map.get(rn.run_id)
                    if isinstance(rep, Mapping) and isinstance(rep.get("summary"), Mapping):
                        run_summaries[rn.run_id] = dict(rep["summary"])
                        continue
                    r_obj = self._repo.get_run(rn.run_id)
                    if r_obj is not None and isinstance(r_obj.summary, Mapping) and r_obj.summary:
                        run_summaries[rn.run_id] = {**{k: arm_meta[k] for k in meta_keys if k in arm_meta}, **dict(r_obj.summary)}
            card = MultiArmComparator().evaluate_study(domain_bundle, run_summaries=run_summaries or None)
            out = card.to_dict()
            out["source"] = "snapshot"
            return out
        except Exception:
            return None

    def _load_study_bundle(self, study_id: str) -> dict[str, Any] | None:
        if not self._control_db_path.is_file():
            return None
        conn = sqlite3.connect(str(self._control_db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM studies WHERE study_id = ?", (study_id,)).fetchone()
            if not row:
                return None
            tracks = [dict(r) for r in conn.execute("SELECT * FROM study_tracks WHERE study_id = ? ORDER BY seq_no ASC", (study_id,)).fetchall()]
            track_ids = [t["track_id"] for t in tracks]
            waves: list[dict[str, Any]] = []
            if track_ids:
                ph = ",".join("?" for _ in track_ids)
                waves = [dict(r) for r in conn.execute(f"SELECT * FROM study_waves WHERE track_id IN ({ph}) ORDER BY wave_no ASC", tuple(track_ids)).fetchall()]
            arms = [dict(r) for r in conn.execute("SELECT * FROM study_arms WHERE study_id = ? ORDER BY seq_no ASC", (study_id,)).fetchall()]
            arm_ids = [a["arm_id"] for a in arms]
            arm_runs: list[dict[str, Any]] = []
            if arm_ids:
                ph = ",".join("?" for _ in arm_ids)
                arm_runs = [dict(r) for r in conn.execute(f"SELECT * FROM study_arm_runs WHERE arm_id IN ({ph})", tuple(arm_ids)).fetchall()]
            waivers = [dict(r) for r in conn.execute("SELECT * FROM study_waivers WHERE study_id = ?", (study_id,)).fetchall()]
            return {
                "study": dict(row),
                "tracks": tracks,
                "waves": waves,
                "arms": arms,
                "arm_runs": arm_runs,
                "waivers": waivers,
            }
        finally:
            conn.close()
