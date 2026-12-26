"""Scoped streaming tar.gz exporter producing inferbench.export.v1 + handback_compat/."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from inferbench import EXPORT_SCHEMA_VERSION
from inferbench.domain.env_snapshot import ENV_SNAPSHOT_FILENAME, build_environment_snapshot
from inferbench.domain.models import ExportFileEntry, ExportManifest
from inferbench.domain.policies import redact_text, scan_text_for_secrets
from inferbench.domain.protocol import generate_id
from inferbench.ports.export import ExportScope
from inferbench.ports.storage import ArtifactStorePort, ExperimentPlanRepoPort, RunRepoPort

__all__ = ["ExportReadRepoPort", "ExportScope", "HandbackV2Exporter", "SecretLeakBlockedError"]


class ExportReadRepoPort(ExperimentPlanRepoPort, RunRepoPort, Protocol):
    """Minimal read-only repository slice required by HandbackV2Exporter."""


class SecretLeakBlockedError(RuntimeError):
    """Raised when unredacted secrets are found and auto_redact is disabled."""


class HandbackV2Exporter:
    """Streams selected experiments/runs into a verified, redacted inferbench.export.v1 tar.gz."""

    def __init__(
        self,
        repo: ExportReadRepoPort,
        artifacts: ArtifactStorePort,
        *,
        service_repo: Any | None = None,
    ) -> None:
        self._repo = repo
        self._artifacts = artifacts
        self._service_repo = service_repo

    def export_to_tar(
        self,
        scope: ExportScope,
        *,
        output_dir: Path,
        export_id: str | None = None,
    ) -> tuple[Path, ExportManifest]:
        output_dir.mkdir(parents=True, exist_ok=True)
        eid = export_id or generate_id("expbundle")
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        ts_slug = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        archive_path = output_dir / f"inferbench_export_{ts_slug}_{eid[-8:]}.tar.gz"

        runs = self._repo.list_runs(
            experiment_ids=scope.experiment_ids,
            since=scope.since,
            until=scope.until,
        )

        # Optional node_ids filter based on run_stages
        if scope.node_ids:
            wanted_nodes = set(scope.node_ids)
            filtered_runs = []
            for run in runs:
                stages = self._repo.list_run_stages(run.run_id)
                if any(s.node_id in wanted_nodes for s in stages):
                    filtered_runs.append(run)
            runs = filtered_runs

        exp_ids = sorted({r.experiment_id for r in runs})
        entries: list[ExportFileEntry] = []
        compat_index_runs: list[dict[str, Any]] = []

        with tarfile.open(archive_path, "w:gz") as tar:
            for exp_id in exp_ids:
                exp = self._repo.get_experiment(exp_id)
                plan = self._repo.get_latest_plan(exp_id)
                if not exp:
                    continue
                exp_payload = {
                    "experiment": exp.to_dict(),
                    "plan": plan.to_dict() if plan else None,
                }
                entries.append(
                    self._add_bytes(
                        tar,
                        f"experiments/{exp_id}/experiment.json",
                        self._sanitize_json_bytes(exp_payload, auto_redact=scope.auto_redact),
                    )
                )

            for run in runs:
                stages = self._repo.list_run_stages(run.run_id)
                run_payload = {
                    "run": run.to_dict(),
                    "stages": [s.to_dict() for s in stages],
                }
                run_prefix = f"experiments/{run.experiment_id}/runs/{run.run_id}"
                entries.append(
                    self._add_bytes(
                        tar,
                        f"{run_prefix}/run.json",
                        self._sanitize_json_bytes(run_payload, auto_redact=scope.auto_redact),
                    )
                )
                compat_index_runs.append(
                    {
                        "experiment_id": run.experiment_id,
                        "run_id": run.run_id,
                        "load_mode": run.load_mode.value,
                        "engine": run.engine.value,
                        "status": run.status.value,
                        "summary": run.summary,
                    }
                )

                has_env_snapshot = False
                if run.artifact_dir:
                    rdir = Path(run.artifact_dir)
                    for fpath in self._artifacts.list_run_files(rdir):
                        rel = fpath.relative_to(rdir).as_posix()
                        if rel == ENV_SNAPSHOT_FILENAME:
                            has_env_snapshot = True
                        raw = self._sanitize_file_bytes(
                            fpath.read_bytes(),
                            filename=rel,
                            auto_redact=scope.auto_redact,
                        )
                        entries.append(self._add_bytes(tar, f"{run_prefix}/{rel}", raw))

                        if scope.include_handback_compat:
                            if rel.endswith("_raw.tar.gz") or rel == "preflight_raw.tar.gz":
                                entries.append(
                                    self._add_bytes(tar, f"handback_compat/{run.run_id}_{fpath.name}", raw)
                                )
                            elif rel.startswith("intel_") and rel.endswith(".tar.gz"):
                                entries.append(
                                    self._add_bytes(tar, f"handback_compat/{run.run_id}_{fpath.name}", raw)
                                )
                if not has_env_snapshot:
                    fallback_env = self._synthesize_export_env_snapshot(
                        run=run,
                        stages=stages,
                        captured_at=now_iso,
                    )
                    if fallback_env is not None:
                        entries.append(
                            self._add_bytes(
                                tar,
                                f"{run_prefix}/{ENV_SNAPSHOT_FILENAME}",
                                self._sanitize_json_bytes(fallback_env, auto_redact=scope.auto_redact),
                            )
                        )

                if scope.include_handback_compat and run.summary:
                    perf_compat_bytes = self._sanitize_json_bytes(
                        {
                            "run_id": run.run_id,
                            "experiment_id": run.experiment_id,
                            "summary": run.summary,
                        },
                        auto_redact=scope.auto_redact,
                    )
                    entries.append(
                        self._add_bytes(tar, f"handback_compat/perf_{run.run_id}.json", perf_compat_bytes)
                    )

            preflight_root = getattr(self._artifacts, "root_dir", None)
            if preflight_root is not None:
                pf_dir = Path(preflight_root) / "_preflight"
                if pf_dir.is_dir():
                    wanted_pf_nodes = {n.lower() for n in scope.node_ids}
                    for pf_file in sorted(pf_dir.glob("*_raw.tar.gz")):
                        if wanted_pf_nodes and not any(
                            pf_file.name.lower().startswith(f"{nid}_") for nid in wanted_pf_nodes
                        ):
                            continue
                        raw = pf_file.read_bytes()
                        entries.append(self._add_bytes(tar, f"preflight/{pf_file.name}", raw))
                        if scope.include_handback_compat:
                            entries.append(self._add_bytes(tar, f"handback_compat/{pf_file.name}", raw))

            if scope.include_handback_compat:
                idx_bytes = self._sanitize_json_bytes(
                    {
                        "schema_version": EXPORT_SCHEMA_VERSION,
                        "compat_mode": "tuning-ledger-v2",
                        "generated_at": now_iso,
                        "runs": compat_index_runs,
                    },
                    auto_redact=scope.auto_redact,
                )
                entries.append(self._add_bytes(tar, "handback_compat/handback_index.json", idx_bytes))

            manifest = ExportManifest(
                schema_version=EXPORT_SCHEMA_VERSION,
                compat_mode="tuning-ledger-v2",
                export_id=eid,
                generated_at=now_iso,
                scope=scope.to_dict(),
                files=tuple(entries),
            )
            self._add_bytes(
                tar,
                "manifest.json",
                (json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
            )

        return archive_path, manifest

    def _synthesize_export_env_snapshot(
        self,
        *,
        run: Any,
        stages: list[Any],
        captured_at: str,
    ) -> dict[str, Any] | None:
        """Fallback synthesis of environment_snapshot.json at export time for historical runs."""
        plan = self._repo.get_latest_plan(run.experiment_id)
        node_ids: set[str] = {str(s.node_id) for s in stages if getattr(s, "node_id", "")}
        service_ids: set[str] = set()
        target_urls: list[str] = []
        models: list[str] = []
        if plan is not None:
            for st in plan.stages:
                node_ids.update(st.effective_node_ids())
                if st.service_id:
                    service_ids.add(str(st.service_id))
                for u in st.target_urls:
                    if u not in target_urls:
                        target_urls.append(str(u))
                if st.model and st.model not in models:
                    models.append(str(st.model))

        nodes_payload: list[dict[str, Any]] = []
        topos_payload: list[dict[str, Any]] = []
        services_payload: list[dict[str, Any]] = []

        get_node = getattr(self._repo, "get_node", None)
        get_topo = getattr(self._repo, "get_node_topology", None)
        for nid in sorted(node_ids):
            if callable(get_node):
                try:
                    n = get_node(nid)
                    if n is not None:
                        nodes_payload.append(n.to_dict())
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
                            services_payload.append(svc.to_dict())
                            seen_sids.add(str(svc.service_id))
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
                            services_payload.append(svc.to_dict())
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

    @staticmethod
    def _add_bytes(tar: tarfile.TarFile, arcname: str, data: bytes) -> ExportFileEntry:
        info = tarfile.TarInfo(name=arcname)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
        return ExportFileEntry(
            path=arcname,
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )

    @staticmethod
    def _sanitize_json_bytes(payload: dict[str, Any], *, auto_redact: bool) -> bytes:
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        leaks = scan_text_for_secrets(text)
        if leaks:
            if not auto_redact:
                raise SecretLeakBlockedError(f"Unredacted secrets detected: {leaks}")
            text = redact_text(text)
        return text.encode("utf-8")

    @staticmethod
    def _sanitize_file_bytes(raw: bytes, *, filename: str, auto_redact: bool) -> bytes:
        low = filename.lower()
        if low.endswith((".json", ".jsonl", ".txt", ".log", ".md", ".csv")):
            text = raw.decode("utf-8", errors="replace")
            leaks = scan_text_for_secrets(text)
            if leaks:
                if not auto_redact:
                    raise SecretLeakBlockedError(f"Unredacted secrets in {filename}: {leaks}")
                return redact_text(text).encode("utf-8")
            return raw
        if low.endswith(".jsonl.gz"):
            text = gzip.decompress(raw).decode("utf-8", errors="replace")
            leaks = scan_text_for_secrets(text)
            if leaks:
                if not auto_redact:
                    raise SecretLeakBlockedError(f"Unredacted secrets in {filename}: {leaks}")
                return gzip.compress(redact_text(text).encode("utf-8"))
            return raw
        return raw
