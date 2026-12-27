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
from inferbench.domain.topology import is_conforming_topology_instance
from inferbench.ports.export import (
    MirrorExportScope,
    MirrorPreviewResult,
    SecretLeakBlockedError,
)

_CHUNK_BYTES = 1024 * 1024  # 1 MiB streaming chunk
_LARGE_FILE_THRESHOLD = 4 * 1024 * 1024  # 4 MiB threshold for streaming fileobj
_TEXT_EXTS = {".json", ".txt", ".log", ".md", ".yaml", ".yml", ".csv", ".jsonl"}
_NS_PER_SEC = 1_000_000_000

# Empirical compressed bytes per row for fast dry_run estimation (within ±15%)
_EST_BYTES_RAW_ROW = 260
_EST_BYTES_ROLLUP_ROW = 180
_EST_BYTES_PROGRESS_ROW = 160
_EST_BYTES_EVENT_ROW = 140
_EST_BYTES_CLUSTER_BASE = 24 * 1024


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


def _sha256_file_chunked(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


class MirrorExporter:
    """Streams full-dimensional inferbench.mirror.v2 archives without loading large files into RAM."""

    def __init__(
        self,
        repo: Any,
        *,
        artifact_root: Path,
        telemetry_db_path: Path | None = None,
        service_repo: Any | None = None,
    ) -> None:
        self._repo = repo
        self._control_db_path = Path(getattr(repo, "db_path", getattr(repo, "_db_path", "")))
        self._artifact_root = Path(artifact_root)
        self._telemetry_db_path = Path(telemetry_db_path) if telemetry_db_path else None
        self._service_repo = service_repo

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
            finally:
                conn.close()

        origin_filter = None if (not scope.origin or scope.origin == "all") else scope.origin
        all_exps = self._repo.list_experiments(origin=origin_filter)
        excluded = set(scope.exclude_experiment_ids or ())
        explicit_ids = set(scope.experiment_ids or ()) | study_exp_ids
        status_set = {s.upper() for s in (scope.statuses or ()) if s}

        since_iso = scope.since
        if not since_iso and scope.mode == "recent_or_all" and scope.recent_days is not None and not explicit_ids:
            since_iso = (datetime.now(timezone.utc) - timedelta(days=int(scope.recent_days))).isoformat(timespec="seconds")

        selected_exps: list[Any] = []
        for exp in all_exps:
            if exp.experiment_id in excluded:
                continue
            if explicit_ids and exp.experiment_id not in explicit_ids:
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

    def preview_export(self, scope: MirrorExportScope) -> MirrorPreviewResult:
        """Fast dry_run preview using indexed COUNT(*) and os.stat().st_size only (target 50-200ms)."""
        domains = scope.effective_domains()
        since_ns, until_ns = self._resolve_metrics_bounds(scope)
        selected_exps, runs, study_ids = self._select_experiments_and_runs(scope)

        node_count = 0
        service_count = 0
        instance_count = 0
        if self._control_db_path.is_file():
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

        raw_count = 0
        rollup_count = 0
        progress_count = 0
        event_count = 0
        if scope.include_metrics and self._telemetry_db_path and self._telemetry_db_path.is_file():
            tconn = sqlite3.connect(str(self._telemetry_db_path), timeout=30.0)
            try:
                tables = {str(r[0]) for r in tconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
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
            finally:
                tconn.close()

        # Estimate artifact sizes via os.stat() only (zero file reads)
        artifact_bytes = 0
        for run in runs:
            rdir = Path(run.artifact_dir) if run.artifact_dir else None
            if rdir and rdir.is_dir():
                for f in rdir.rglob("*"):
                    if f.is_file():
                        try:
                            artifact_bytes += f.stat().st_size
                        except OSError:
                            pass

        preflight_count = 0
        preflight_bytes = 0
        if "preflight" in domains:
            pf_dir = self._artifact_root / "_preflight"
            if pf_dir.is_dir():
                for f in pf_dir.glob("*_raw.tar.gz"):
                    if f.is_file():
                        preflight_count += 1
                        try:
                            preflight_bytes += f.stat().st_size
                        except OSError:
                            pass

        est_bytes = _EST_BYTES_CLUSTER_BASE if "cluster_state" in domains else 0
        if "metrics" in domains:
            if scope.profile == "lightweight":
                est_bytes += rollup_count * _EST_BYTES_ROLLUP_ROW + instance_count * 512
            else:
                est_bytes += (
                    raw_count * _EST_BYTES_RAW_ROW
                    + rollup_count * _EST_BYTES_ROLLUP_ROW
                    + progress_count * _EST_BYTES_PROGRESS_ROW
                    + event_count * _EST_BYTES_EVENT_ROW
                )
        est_bytes += int(artifact_bytes * 0.55) + preflight_bytes
        est_sec = max(0.2, est_bytes / (45.0 * 1024 * 1024))

        return MirrorPreviewResult(
            schema_version=MIRROR_SCHEMA_VERSION,
            profile=scope.profile,
            domains=domains,
            counts={
                "nodes": node_count,
                "services": service_count,
                "instances": instance_count,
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

        def _notify(pct: int, label: str) -> None:
            if progress_cb:
                progress_cb(pct, label)

        _notify(5, "筛选导出范围与元数据")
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

        def _add_file_streaming(tar: tarfile.TarFile, arcname: str, src_path: Path) -> str:
            nonlocal total_uncompressed
            size = src_path.stat().st_size
            if size <= _LARGE_FILE_THRESHOLD and src_path.suffix.lower() in _TEXT_EXTS:
                raw_text = src_path.read_text(encoding="utf-8", errors="replace")
                cleaned = _sanitize_text(raw_text, auto_redact=scope.auto_redact, source_label=arcname)
                return _add_bytes(tar, arcname, cleaned.encode("utf-8"))
            digest, byte_len = _sha256_file_chunked(src_path)
            info = tarfile.TarInfo(name=arcname)
            info.size = byte_len
            info.mtime = int(time.time())
            with src_path.open("rb") as fh:
                tar.addfile(info, fh)
            manifest_files.append({"path": arcname, "size": byte_len, "sha256": digest})
            total_uncompressed += byte_len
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
                "preflight_files": 0,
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
                        _notify(15, "打包实时集群态势与拓扑")
                        for fname, key in (
                            ("nodes.json", "nodes"),
                            ("node_runtime_snapshots.json", "node_runtime_snapshots"),
                            ("services.json", "services"),
                            ("node_topologies.json", "node_topologies"),
                            ("global_topology.json", "global_topology"),
                            ("topology_changes.json", "topology_changes"),
                        ):
                            data = _sanitize_json_bytes(
                                cluster_state.get(key, [] if fname != "global_topology.json" else {}),
                                auto_redact=scope.auto_redact,
                                source_label=f"cluster_state/{fname}",
                            )
                            _add_bytes(tar, f"cluster_state/{fname}", data)

                    # 3. Domain 2: metrics/
                    if "metrics" in domains:
                        _notify(35, "流式物化分实例高维指标与宽表")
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
                        )

                    # 4. Domain 3a: experiments/
                    if "experiments" in domains and selected_exps:
                        _notify(60, "打包实验计划与运行制品")
                        runs_by_exp: dict[str, list[Any]] = {}
                        for r in runs:
                            runs_by_exp.setdefault(r.experiment_id, []).append(r)
                        for exp in selected_exps:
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
                                    for f in sorted(rdir.rglob("*")):
                                        if not f.is_file():
                                            continue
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
                                        _add_file_streaming(
                                            tar,
                                            f"experiments/{exp.experiment_id}/runs/{run.run_id}/{rel}",
                                            f,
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

                    # 5. Domain 3b: studies/
                    if "studies" in domains and study_ids:
                        _notify(78, "打包 A/B/N 对照实验元数据")
                        for sid in study_ids:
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

                    # 6. Domain 4: preflight/
                    if "preflight" in domains:
                        _notify(88, "打包原始环境采集证据")
                        pf_dir = self._artifact_root / "_preflight"
                        if pf_dir.is_dir() and scope.sensitivity_mode != "redacted":
                            for f in sorted(pf_dir.glob("*_raw.tar.gz")):
                                if f.is_file():
                                    _add_file_streaming(tar, f"preflight/{f.name}", f)

                    # 7. Trailing manifest.json
                    _notify(95, "生成尾部校验清单 manifest.json")
                    manifest = {
                        "schema_version": MIRROR_SCHEMA_VERSION,
                        "export_id": exp_id,
                        "generated_at": generated_at,
                        "header_sha256": header_sha256,
                        "total_uncompressed_bytes": total_uncompressed,
                        "scope": scope.to_dict(),
                        "files": manifest_files,
                    }
                    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
                    _add_bytes(tar, "manifest.json", manifest_bytes)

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
        add_file_streaming: Callable[[tarfile.TarFile, str, Path], str],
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
                if scope.profile != "lightweight":
                    add_file_streaming(tar, "metrics/run_progress_samples.jsonl.gz", prog_gz)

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
                add_file_streaming(tar, "metrics/instance_metrics_summary.csv", summary_csv)
                if scope.profile != "lightweight":
                    add_file_streaming(tar, "metrics/node_telemetry_raw.jsonl.gz", raw_gz)
                if scope.include_instance_wide_table and wide_gz.is_file():
                        add_file_streaming(tar, "metrics/instance_metrics_wide.jsonl.gz", wide_gz)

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
                add_file_streaming(tar, "metrics/node_telemetry_rollup.jsonl.gz", rollup_gz)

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
                add_file_streaming(tar, "metrics/observability_events.jsonl.gz", ev_gz)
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
