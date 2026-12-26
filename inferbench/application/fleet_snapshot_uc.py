"""Application use case orchestrating filtered fleet export and isolated offline mirrors."""

from __future__ import annotations

import hashlib
import json
import tarfile
import tempfile
import threading
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from inferbench.domain.fleet_snapshot import FLEET_SNAPSHOT_SCHEMA_VERSION, FleetExportScope
from inferbench.domain.models import ActorKind, AuditEvent
from inferbench.domain.protocol import generate_id
from inferbench.ports.export import ExportScope
from inferbench.ports.fleet_snapshot import (
    FleetSnapshotExporterPort,
    FleetSnapshotValidationError,
    OfflineSnapshotStorePort,
)

_EXPERIMENT_EXPORT_SCHEMA = "inferbench.export.v1"
_MAX_SNIFF_MANIFEST_BYTES = 16 * 1024 * 1024
_MAX_EMBEDDED_TAR_BYTES = 512 * 1024 * 1024
_STREAM_CHUNK_BYTES = 1024 * 1024
_MAX_CACHED_EXPORTS = 64
_MAX_EXPORT_FILES_ON_DISK = 32


def _sniff_archive_manifest(archive_path: Path) -> tuple[dict[str, Any], bool]:
    """Identify archive schema and embedded-experiments presence with minimal decompression."""
    try:
        with tarfile.open(archive_path, mode="r:gz") as tf:
            manifest_member = None
            has_embedded = False
            for member in tf:
                if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                    raise FleetSnapshotValidationError(f"Unsafe archive entry type rejected: {member.name!r}")
                norm = member.name.replace("\\", "/").lstrip("./")
                if ".." in norm.split("/") or norm.startswith("/"):
                    raise FleetSnapshotValidationError(f"Unsafe archive entry path: {member.name!r}")
                if norm == "archive_header.json" and member.isfile():
                    if member.size > _MAX_SNIFF_MANIFEST_BYTES:
                        raise FleetSnapshotValidationError("archive_header.json exceeds size limit")
                    fp = tf.extractfile(member)
                    if fp is not None:
                        hdr = json.loads(fp.read(_MAX_SNIFF_MANIFEST_BYTES + 1).decode("utf-8"))
                        if isinstance(hdr, dict) and hdr.get("schema_version") == FLEET_SNAPSHOT_SCHEMA_VERSION:
                            return hdr, bool(hdr.get("has_embedded_experiments"))
                elif norm == "manifest.json":
                    if member.size > _MAX_SNIFF_MANIFEST_BYTES:
                        raise FleetSnapshotValidationError("manifest.json exceeds size limit")
                    manifest_member = member
                    fp = tf.extractfile(member)
                    if fp is None:
                        raise FleetSnapshotValidationError("Unable to read manifest.json")
                    manifest = json.loads(fp.read(_MAX_SNIFF_MANIFEST_BYTES + 1).decode("utf-8"))
                    if not isinstance(manifest, dict):
                        raise FleetSnapshotValidationError("manifest.json must be a JSON object")
                    if str(manifest.get("schema_version") or "").strip() == _EXPERIMENT_EXPORT_SCHEMA:
                        return manifest, False
                    counts = manifest.get("counts") if isinstance(manifest.get("counts"), Mapping) else {}
                    if "embedded_experiment_archive" in counts:
                        return manifest, bool(int(counts.get("embedded_experiment_archive") or 0))
                    # Legacy archive without embedded_experiment_archive count: scan remaining members.
                    for rest in tf:
                        if rest.issym() or rest.islnk() or rest.isdev() or rest.isfifo():
                            raise FleetSnapshotValidationError(f"Unsafe archive entry type rejected: {rest.name!r}")
                        rnorm = rest.name.replace("\\", "/").lstrip("./")
                        if ".." in rnorm.split("/") or rnorm.startswith("/"):
                            raise FleetSnapshotValidationError(f"Unsafe archive entry path: {rest.name!r}")
                        if rnorm == "embedded_experiments.tar.gz":
                            has_embedded = True
                            break
                    return manifest, has_embedded
                elif norm == "embedded_experiments.tar.gz":
                    has_embedded = True
            if manifest_member is None:
                raise FleetSnapshotValidationError("Missing manifest.json in snapshot archive")
            raise FleetSnapshotValidationError("Unable to read manifest.json")
    except FleetSnapshotValidationError:
        raise
    except (tarfile.TarError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FleetSnapshotValidationError(f"Invalid .tar.gz snapshot archive: {exc}") from exc


def _extract_verified_embedded_experiments(archive_path: Path, manifest: Mapping[str, Any]) -> Path | None:
    """Stream embedded_experiments.tar.gz to a temp file while verifying its manifest SHA-256."""
    expected_sha = ""
    for entry in manifest.get("files") or ():
        if isinstance(entry, Mapping) and str(entry.get("path") or "").lstrip("./") == "embedded_experiments.tar.gz":
            expected_sha = str(entry.get("sha256") or "").lower()
            break
    out_path: Path | None = None
    actual_sha = ""
    found_embedded = False
    try:
        with tarfile.open(archive_path, mode="r:gz") as tf:
            for member in tf:
                norm = member.name.replace("\\", "/").lstrip("./")
                if norm == "embedded_experiments.tar.gz" and member.isfile():
                    if member.size > _MAX_EMBEDDED_TAR_BYTES:
                        raise FleetSnapshotValidationError("embedded_experiments.tar.gz exceeds 512 MiB limit")
                    fp = tf.extractfile(member)
                    if fp is None:
                        continue
                    h = hashlib.sha256()
                    written = 0
                    with tempfile.NamedTemporaryFile(prefix="ib_embexp_", suffix=".tar.gz", delete=False) as out:
                        out_path = Path(out.name)
                        while True:
                            chunk = fp.read(_STREAM_CHUNK_BYTES)
                            if not chunk:
                                break
                            written += len(chunk)
                            if written > _MAX_EMBEDDED_TAR_BYTES:
                                raise FleetSnapshotValidationError("embedded_experiments.tar.gz exceeds 512 MiB limit")
                            h.update(chunk)
                            out.write(chunk)
                    actual_sha = h.hexdigest()
                    found_embedded = True
                    if expected_sha:
                        break
                elif not expected_sha and norm == "manifest.json" and member.isfile():
                    if member.size > _MAX_SNIFF_MANIFEST_BYTES:
                        raise FleetSnapshotValidationError("manifest.json exceeds size limit")
                    fp = tf.extractfile(member)
                    if fp is not None:
                        full_manifest = json.loads(fp.read(_MAX_SNIFF_MANIFEST_BYTES + 1).decode("utf-8"))
                        if isinstance(full_manifest, Mapping):
                            for entry in full_manifest.get("files") or ():
                                if (
                                    isinstance(entry, Mapping)
                                    and str(entry.get("path") or "").lstrip("./") == "embedded_experiments.tar.gz"
                                ):
                                    expected_sha = str(entry.get("sha256") or "").lower()
                                    break
                    if found_embedded:
                        break
        if not found_embedded or not expected_sha:
            if out_path is not None:
                out_path.unlink(missing_ok=True)
            return None
        if actual_sha != expected_sha:
            raise FleetSnapshotValidationError(
                f"embedded_experiments.tar.gz SHA-256 mismatch: expected {expected_sha}, got {actual_sha}"
            )
        return out_path
    except Exception:
        if out_path is not None:
            out_path.unlink(missing_ok=True)
        raise


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class FleetSnapshotUseCase:
    """Coordinates truth-source filtering, async fleet export, safe import, and RO mirror queries."""

    def __init__(
        self,
        *,
        audit_repo: Any,
        topology_service: Any,
        service_registry: Any,
        exporter: FleetSnapshotExporterPort,
        importer: Any,
        store: OfflineSnapshotStorePort,
        exports_dir: Path,
        experiment_exporter: Any = None,
        experiment_importer: Any = None,
        event_callback: Any = None,
    ) -> None:
        self._audit = audit_repo
        self._topology = topology_service
        self._services = service_registry
        self._exporter = exporter
        self._importer = importer
        self._store = store
        self._exports_dir = Path(exports_dir)
        self._exports_dir.mkdir(parents=True, exist_ok=True)
        self._exp_exporter = experiment_exporter
        self._exp_importer = experiment_importer
        self._emit = event_callback or (lambda _ev: None)
        self._lock = threading.RLock()
        self._exports: dict[str, dict[str, Any]] = {}

    @property
    def exports_dir(self) -> Path:
        return self._exports_dir

    def _filtered_truth_sources(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        topo = self._topology.build_global_topology()
        svcs = self._services.list_services()
        return dict(topo), [dict(s) for s in svcs]

    def _audit_event(self, actor: ActorKind | str, action: str, target_id: str, detail: Mapping[str, Any]) -> None:
        eff_actor = actor if isinstance(actor, ActorKind) else ActorKind.HUMAN
        if isinstance(actor, str):
            try:
                eff_actor = ActorKind(actor.strip().lower())
            except ValueError:
                eff_actor = ActorKind.HUMAN
        self._audit.append_audit_event(
            AuditEvent(
                event_id=generate_id("ev"),
                ts=_now_iso(),
                actor=eff_actor,
                action=action,
                target_type="fleet_snapshot",
                target_id=target_id,
                detail=dict(detail),
            )
        )

    # --- Filtered Production Export ---

    def preview_export(self, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        scope = FleetExportScope.from_dict(payload)
        topo, svcs = self._filtered_truth_sources()
        preview = self._exporter.preview(scope, global_topology=topo, services=svcs)
        return preview.to_dict()

    def _prune_exports_locked(self) -> None:
        if len(self._exports) <= _MAX_CACHED_EXPORTS:
            return
        removable = [eid for eid, rec in self._exports.items() if rec.get("status") != "running"]
        excess = len(self._exports) - _MAX_CACHED_EXPORTS
        for eid in removable[:excess]:
            self._exports.pop(eid, None)

    def _prune_export_files_on_disk_locked(self, *, keep_latest: int = _MAX_EXPORT_FILES_ON_DISK) -> None:
        """Keep only the newest completed export archives on disk to prevent unbounded disk growth."""
        cap = max(1, int(keep_latest))
        active_paths = {
            str(rec.get("archive_path") or "")
            for rec in self._exports.values()
            if str(rec.get("status") or "").lower() == "running" and rec.get("archive_path")
        }
        try:
            files = sorted(
                (p for p in self._exports_dir.glob("*.tar.gz") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            return
        for old_path in files[cap:]:
            if str(old_path) in active_paths:
                continue
            try:
                old_path.unlink(missing_ok=True)
            except OSError:
                pass

    def list_running_export_ids(self) -> list[str]:
        with self._lock:
            return [
                eid
                for eid, rec in self._exports.items()
                if str(rec.get("status") or "").lower() == "running"
            ]

    def _build_embedded_experiments_tar(
        self,
        scope: FleetExportScope,
        topo: Mapping[str, Any],
        svcs: list[dict[str, Any]],
        *,
        actor: ActorKind | str = ActorKind.HUMAN,
        precomputed: tuple[int, int, dict[str, Any]] | None = None,
    ) -> Path | None:
        if not scope.embed_linked_experiments_bundle or self._exp_exporter is None:
            return None
        from inferbench.domain.fleet_snapshot import ns_to_iso, resolve_export_window_ns

        linked_exp_ids: tuple[str, ...] = ()
        if precomputed is not None:
            start_ns, end_ns, selected = precomputed
            linked = selected.get("linked_experiments") or ()
            if not linked:
                return None
            linked_exp_ids = tuple(
                sorted({str(x.get("experiment_id") or "") for x in linked if x.get("experiment_id")})
            )
            node_ids = tuple(sorted(selected.get("selected_nids") or ()))
        else:
            start_ns, end_ns = resolve_export_window_ns(window=scope.window, since=scope.since, until=scope.until)
            preview = self._exporter.preview(scope, global_topology=topo, services=svcs)
            if not preview.counts.get("linked_experiments"):
                return None
            node_ids = preview.node_ids
        eff_actor = actor if isinstance(actor, ActorKind) else ActorKind.HUMAN
        exp_scope = ExportScope(
            experiment_ids=linked_exp_ids,
            node_ids=() if linked_exp_ids else node_ids,
            since=None if linked_exp_ids else (scope.since or ns_to_iso(start_ns)),
            until=None if linked_exp_ids else (scope.until or ns_to_iso(end_ns)),
            origin="local",
            include_handback_compat=True,
            auto_redact=True,
        )
        tmp_dir = Path(tempfile.mkdtemp(prefix="ib_combo_exp_"))
        try:
            tar_path, _manifest = self._exp_exporter.execute(exp_scope, output_dir=tmp_dir, actor=eff_actor)
            return tar_path
        except Exception:
            for p in tmp_dir.glob("*"):
                p.unlink(missing_ok=True)
            tmp_dir.rmdir()
            raise

    def _run_export(self, export_id: str, scope: FleetExportScope, actor: ActorKind | str) -> dict[str, Any]:
        emb_tar: Path | None = None
        try:
            topo, svcs = self._filtered_truth_sources()
            precomputed = (
                self._exporter.select_entities_for_scope(scope, global_topology=topo, services=svcs)
                if hasattr(self._exporter, "select_entities_for_scope")
                else None
            )
            emb_tar = self._build_embedded_experiments_tar(scope, topo, svcs, actor=actor, precomputed=precomputed)
            export_kwargs: dict[str, Any] = {
                "export_id": export_id,
                "global_topology": topo,
                "services": svcs,
                "embedded_experiments_tar": emb_tar,
            }
            if precomputed is not None:
                export_kwargs["precomputed"] = precomputed
            archive_path, manifest = self._exporter.export_to_tar(
                scope,
                self._exports_dir,
                **export_kwargs,
            )
            rec = {
                "export_id": export_id,
                "status": "completed",
                "filename": archive_path.name,
                "archive_path": str(archive_path),
                "size_bytes": archive_path.stat().st_size,
                "sensitivity_mode": manifest.sensitivity_mode,
                "contains_real_ips": manifest.contains_real_ips,
                "source_cluster": manifest.source_cluster,
                "display_name": manifest.display_name,
                "counts": dict(manifest.counts),
                "filter_stats": dict(manifest.filter_stats),
                "updated_at": _now_iso(),
                "error": "",
            }
            with self._lock:
                self._exports[export_id] = rec
                self._prune_exports_locked()
                self._prune_export_files_on_disk_locked()
            self._audit_event(
                actor,
                "fleet_export_created",
                export_id,
                {
                    "filename": archive_path.name,
                    "sensitivity_mode": manifest.sensitivity_mode,
                    "contains_real_ips": manifest.contains_real_ips,
                    "counts": manifest.counts,
                },
            )
            self._emit({"type": "fleet_export_completed", "export_id": export_id, "filename": archive_path.name})
            return dict(rec)
        except Exception as exc:
            rec = {
                "export_id": export_id,
                "status": "failed",
                "filename": "",
                "archive_path": "",
                "size_bytes": 0,
                "updated_at": _now_iso(),
                "error": str(exc),
            }
            with self._lock:
                self._exports[export_id] = rec
                self._prune_exports_locked()
            return dict(rec)
        finally:
            if emb_tar is not None:
                parent = emb_tar.parent
                emb_tar.unlink(missing_ok=True)
                try:
                    parent.rmdir()
                except OSError:
                    pass

    def create_export(
        self,
        payload: Mapping[str, Any] | None,
        *,
        actor: ActorKind | str = ActorKind.HUMAN,
        async_mode: bool = False,
    ) -> dict[str, Any]:
        scope = FleetExportScope.from_dict(payload)
        export_id = generate_id("fltexp")
        if not async_mode:
            return self._run_export(export_id, scope, actor)
        pending = {
            "export_id": export_id,
            "status": "running",
            "filename": "",
            "archive_path": "",
            "size_bytes": 0,
            "sensitivity_mode": scope.sensitivity_mode,
            "contains_real_ips": (scope.sensitivity_mode == "internal_raw"),
            "source_cluster": scope.source_cluster,
            "updated_at": _now_iso(),
            "error": "",
        }
        with self._lock:
            self._exports[export_id] = pending
            self._prune_exports_locked()
        thread = threading.Thread(
            target=self._run_export,
            args=(export_id, scope, actor),
            name=f"inferbench-fleet-export-{export_id[-6:]}",
            daemon=True,
        )
        thread.start()
        return dict(pending)

    def get_export(self, export_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._exports.get(export_id)
            if rec is None:
                raise KeyError(f"Fleet export not found: {export_id}")
            return dict(rec)

    def public_export_record(self, rec: Mapping[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in rec.items() if k != "archive_path"}

    # --- Offline Snapshot Import & Lifecycle ---

    def import_archive(
        self,
        archive_path: Path,
        *,
        imported_by: str = "human",
        actor: ActorKind | str = ActorKind.HUMAN,
        conflict_policy: str = "skip",
        display_name: str = "",
        source_cluster: str = "",
        notes: str = "",
        source_filename: str = "",
        extract_embedded_to: Path | None = None,
        precomputed_archive_sha256: str | None = None,
    ) -> dict[str, Any]:
        import_kwargs: dict[str, Any] = {
            "imported_by": imported_by,
            "conflict_policy": conflict_policy,
            "display_name": display_name,
            "source_cluster": source_cluster,
            "notes": notes,
            "source_filename": source_filename,
        }
        if extract_embedded_to is not None:
            import_kwargs["extract_embedded_to"] = extract_embedded_to
        if precomputed_archive_sha256:
            import_kwargs["precomputed_archive_sha256"] = precomputed_archive_sha256
        result = self._importer.import_from_tar(archive_path, **import_kwargs)
        snap = result.get("snapshot") or {}
        if result.get("status") == "imported":
            self._audit_event(
                actor,
                "offline_snapshot_imported",
                str(snap.get("snapshot_id") or ""),
                {
                    "display_name": snap.get("display_name"),
                    "source_cluster": snap.get("source_cluster"),
                    "sensitivity_mode": snap.get("sensitivity_mode"),
                    "contains_real_ips": snap.get("contains_real_ips"),
                    "source_filename": source_filename or archive_path.name,
                },
            )
        return result

    def import_auto(
        self,
        archive_path: Path,
        *,
        imported_by: str = "human",
        actor: ActorKind | str = ActorKind.HUMAN,
        conflict_policy: str = "skip",
        display_name: str = "",
        source_cluster: str = "",
        notes: str = "",
        source_filename: str = "",
        precomputed_archive_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Auto-detect and import experiment snapshots, fleet mirrors, or unified combo bundles."""
        manifest, has_embedded = _sniff_archive_manifest(archive_path)
        schema = str(manifest.get("schema_version") or "").strip()
        if schema == _EXPERIMENT_EXPORT_SCHEMA:
            if self._exp_importer is None:
                raise FleetSnapshotValidationError("Experiment snapshot importer is not configured")
            exp_policy = "skip" if conflict_policy == "allow_duplicate" else conflict_policy
            exp_res = self._exp_importer.execute(
                archive_path,
                conflict_policy=exp_policy,
                actor=actor,
                source_filename=source_filename or archive_path.name,
            )
            self._emit({"type": "snapshot_imported", "import_id": exp_res.import_id})
            return {
                "bundle_kind": "experiment_snapshot",
                "status": "imported" if (exp_res.imported_experiments or exp_res.imported_runs) else "skipped",
                "experiment_import": exp_res.to_dict(),
                "snapshot": None,
            }
        if schema == FLEET_SNAPSHOT_SCHEMA_VERSION:
            want_embedded = bool(has_embedded and self._exp_importer is not None)
            pre_emb_tmp: Path | None = None
            if want_embedded:
                with tempfile.NamedTemporaryFile(prefix="ib_embexp_", suffix=".tar.gz", delete=False) as tf:
                    pre_emb_tmp = Path(tf.name)
            try:
                fleet_res = self.import_archive(
                    archive_path,
                    imported_by=imported_by,
                    actor=actor,
                    conflict_policy=conflict_policy,
                    display_name=display_name,
                    source_cluster=source_cluster,
                    notes=notes,
                    source_filename=source_filename,
                    extract_embedded_to=pre_emb_tmp,
                    precomputed_archive_sha256=precomputed_archive_sha256,
                )
                snap = fleet_res.get("snapshot") or {}
                exp_import_dict: dict[str, Any] | None = None
                bundle_kind = "fleet_mirror"
                exp_imported_any = False
                if want_embedded:
                    emb_tmp: Path | None = None
                    if fleet_res.pop("embedded_experiments_extracted", False) and pre_emb_tmp is not None and pre_emb_tmp.is_file():
                        emb_tmp = pre_emb_tmp
                    else:
                        if pre_emb_tmp is not None:
                            pre_emb_tmp.unlink(missing_ok=True)
                            pre_emb_tmp = None
                        emb_tmp = _extract_verified_embedded_experiments(archive_path, manifest)
                    if emb_tmp is not None:
                        try:
                            exp_policy = "skip" if conflict_policy == "allow_duplicate" else conflict_policy
                            extra_meta = {
                                "linked_offline_snapshot_id": str(snap.get("snapshot_id") or ""),
                                "linked_source_cluster": str(snap.get("source_cluster") or ""),
                            }
                            exp_res = self._exp_importer.execute(
                                emb_tmp,
                                conflict_policy=exp_policy,
                                actor=actor,
                                source_filename=f"{source_filename or archive_path.name}::embedded_experiments.tar.gz",
                                extra_import_meta=extra_meta,
                            )
                            exp_import_dict = exp_res.to_dict()
                            exp_imported_any = bool(exp_res.imported_experiments or exp_res.imported_runs)
                            bundle_kind = "unified_bundle"
                            self._emit({"type": "snapshot_imported", "import_id": exp_res.import_id})
                        finally:
                            emb_tmp.unlink(missing_ok=True)
                            if emb_tmp == pre_emb_tmp:
                                pre_emb_tmp = None
                eff_status = "imported" if (fleet_res.get("status") == "imported" or exp_imported_any) else fleet_res.get("status", "skipped")
                return {
                    **fleet_res,
                    "status": eff_status,
                    "bundle_kind": bundle_kind,
                    "experiment_import": exp_import_dict,
                }
            finally:
                if pre_emb_tmp is not None:
                    pre_emb_tmp.unlink(missing_ok=True)
        raise FleetSnapshotValidationError(f"Unsupported offline archive schema_version: {schema!r}")

    def list_snapshots(self) -> list[dict[str, Any]]:
        return self._store.list_snapshots()

    def get_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        return self._store.get_snapshot(snapshot_id)

    def update_snapshot(
        self,
        snapshot_id: str,
        *,
        display_name: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        return self._store.update_snapshot_meta(snapshot_id, display_name=display_name, notes=notes)

    def delete_snapshot(self, snapshot_id: str, *, actor: ActorKind | str = ActorKind.HUMAN) -> dict[str, Any]:
        res = self._store.delete_snapshot(snapshot_id)
        self._audit_event(actor, "offline_snapshot_deleted", snapshot_id, res)
        return res

    # --- Isolated Read-Only Queries ---

    def get_overview(self, snapshot_id: str) -> dict[str, Any]:
        return self._store.get_overview(snapshot_id)

    def list_nodes(self, snapshot_id: str) -> list[dict[str, Any]]:
        return self._store.list_nodes(snapshot_id)

    def get_node_observability(self, snapshot_id: str, node_id: str) -> dict[str, Any]:
        return self._store.get_node_observability(snapshot_id, node_id)

    def query_node_telemetry(
        self,
        snapshot_id: str,
        node_id: str,
        *,
        window: str = "all",
        since_ts_ns: int | None = None,
        until_ts_ns: int | None = None,
        granularity: str = "auto",
        limit: int = 360,
    ) -> dict[str, Any]:
        return self._store.query_node_telemetry(
            snapshot_id,
            node_id,
            window=window,
            since_ts_ns=since_ts_ns,
            until_ts_ns=until_ts_ns,
            granularity=granularity,
            limit=limit,
        )

    def list_services(self, snapshot_id: str) -> list[dict[str, Any]]:
        return self._store.list_services(snapshot_id)

    def get_service(self, snapshot_id: str, service_id: str) -> dict[str, Any]:
        return self._store.get_service(snapshot_id, service_id)

    def query_service_telemetry(
        self,
        snapshot_id: str,
        service_id: str,
        *,
        window: str = "all",
        since_ts_ns: int | None = None,
        until_ts_ns: int | None = None,
        granularity: str = "auto",
        limit: int = 360,
    ) -> dict[str, Any]:
        return self._store.query_service_telemetry(
            snapshot_id,
            service_id,
            window=window,
            since_ts_ns=since_ts_ns,
            until_ts_ns=until_ts_ns,
            granularity=granularity,
            limit=limit,
        )

    def get_global_topology(self, snapshot_id: str) -> dict[str, Any]:
        return self._store.get_global_topology(snapshot_id)

    def get_node_topology(self, snapshot_id: str, node_id: str) -> dict[str, Any]:
        return self._store.get_node_topology(snapshot_id, node_id)

    def list_topology_changes(
        self,
        snapshot_id: str,
        *,
        node_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return self._store.list_topology_changes(snapshot_id, node_id=node_id, limit=limit)

    def list_events(
        self,
        snapshot_id: str,
        *,
        node_id: str | None = None,
        severity: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        return self._store.list_events(snapshot_id, node_id=node_id, severity=severity, limit=limit)

    def list_linked_experiments(self, snapshot_id: str, *, service_id: str | None = None) -> list[dict[str, Any]]:
        return self._store.list_linked_experiments(snapshot_id, service_id=service_id)

    def compare_snapshots(self, left_id: str, right_id: str) -> dict[str, Any]:
        return self._store.compare_snapshots(left_id, right_id)
