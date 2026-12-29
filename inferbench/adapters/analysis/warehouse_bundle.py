"""Importer from manifest-driven offline analysis bundles into sanitized evidence and SQLite warehouse."""

from __future__ import annotations

import hashlib
import json
import tarfile
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from inferbench.adapters.analysis.bundle_ingestor import BundleIngestor
from inferbench.adapters.analysis.evidence_sanitizer import (
    extract_round_context,
    metrics_from_raw_requests,
    round_and_arm_from_path,
    sanitize_evidence_payload,
    secret_scan_view,
)
from inferbench.adapters.analysis.intel_scorer import IntelSandboxScorer
from inferbench.adapters.analysis.metadata_extractors import (
    extract_host_baseline_text,
    extract_models_info,
    extract_prometheus_meta_text,
    extract_s0_bundle_metadata,
    extract_sglang_server_info,
    is_sglang_server_info,
    merge_metadata_dict,
)
from inferbench.adapters.storage.evidence_vault import (
    DEFAULT_REDACTION_POLICY_VERSION,
    LocalEvidenceVault,
    contains_sensitive_material,
)
from inferbench.adapters.storage.warehouse_sqlite import SqliteEvidenceWarehouse
from inferbench.domain.evidence import calculation_key
from inferbench.domain.intelligence import INTEL_UNIFIED_SOURCE_SUITE
from inferbench.domain.policies import scan_text_for_secrets

IMPORTER_VERSION = "warehouse-bundle-v1"

class WarehouseBundleIngestor:
    """Ingest evidence by archive-relative identity without collapsing equal basenames."""

    def __init__(
        self,
        warehouse: SqliteEvidenceWarehouse,
        vault: LocalEvidenceVault,
        *,
        importer_version: str = IMPORTER_VERSION,
        redaction_policy_version: str = DEFAULT_REDACTION_POLICY_VERSION,
        round_scope_overrides: Mapping[str, str] | None = None,
    ) -> None:
        self.warehouse = warehouse
        self.vault = vault
        self.importer_version = importer_version
        self.redaction_policy_version = redaction_policy_version
        self.round_scope_overrides = {
            str(key).strip(): str(value).strip()
            for key, value in (round_scope_overrides or {}).items()
            if str(value).strip() in {"full", "perf_only", "ext_intel_only", "partial"}
        }

    def ingest_archive(
        self,
        archive: Path,
        *,
        work_dir: Path,
        batch_id: str,
        campaign_id: str = "",
        week_code: str = "",
        resource_id: str = "",
        label: str = "",
        allow_artifact_upgrade: bool = False,
        allow_metadata_enrichment: bool = False,
    ) -> dict[str, Any]:
        archive_path = Path(archive).resolve()
        archive_bytes = archive_path.read_bytes()
        quarantine_path = self.vault.quarantine_bytes(archive_bytes)
        ingested = BundleIngestor().ingest(archive_path, work_dir=Path(work_dir))
        base = ingested.extracted_dir
        manifest = dict(ingested.manifest or {})
        metadata = self._manifest_index(manifest)
        manifest_path = base / "manifest.json"
        archive_sha = hashlib.sha256(archive_bytes).hexdigest()
        manifest_sha = (
            hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            if manifest_path.is_file()
            else archive_sha
        )
        registered = self.warehouse.register_batch(
            {
                "batch_id": batch_id,
                "source_archive_sha256": archive_sha,
                "manifest_sha256": manifest_sha,
                "importer_version": self.importer_version,
                "status": "PARSED",
                "started_at": str(manifest.get("generated_at") or ""),
            }
        )
        if registered.get("disposition") == "NO_CHANGE":
            return {
                "ok": True,
                "batch_id": str(registered["batch_id"]),
                "disposition": "NO_CHANGE",
                "quarantine_object": quarantine_path.name,
                "rounds": [],
                "round_count": 0,
                "blocked": [],
                "ignored": [],
                "errors": [],
            }
        batch_id = str(registered["batch_id"])
        self.warehouse.update_batch_status(batch_id, "PARSED")

        is_mirror_v2 = str(manifest.get("schema_version") or "") == "inferbench.mirror.v2"
        grouped: dict[tuple[str, str, str], list[tuple[Path, Any, dict[str, Any]]]] = defaultdict(list)
        blocked: list[dict[str, Any]] = []
        ignored: list[str] = []
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(base).as_posix()
            top = rel.split("/", 1)[0]
            # Three-tier directory whitelist for inferbench.mirror.v2:
            # Tier 2 (silent skip): header.json, manifest.json, cluster_state/, metrics/
            if rel in {"header.json", "manifest.json"} or top in {"cluster_state", "metrics"}:
                continue
            # Tier 3 (unknown paths in mirror.v2): record as ignored, never QUARANTINED
            if is_mirror_v2 and top not in {"experiments", "studies", "preflight"}:
                ignored.append(rel)
                continue
            name_lower = path.name.lower()
            is_intel_tar = name_lower.startswith("intel_") and name_lower.endswith(".tar.gz")
            is_raw_tar = name_lower.endswith("_raw.tar.gz")
            is_jsonl = path.suffix.lower() == ".jsonl"
            is_json = path.suffix.lower() == ".json"
            is_host_baseline = name_lower.startswith("host_baseline_") and path.suffix.lower() == ".txt"
            is_metrics_post = name_lower.startswith("metrics_post_") and path.suffix.lower() == ".txt"
            if not (is_json or is_jsonl or is_intel_tar or is_raw_tar or is_host_baseline or is_metrics_post):
                continue
            if path.name in {"manifest.json", "header.json", "experiment.json", "run.json"}:
                continue
            meta = dict(metadata.get(rel) or {})
            try:
                if is_intel_tar:
                    payload = self._read_intel_tar_payload(path)
                elif is_raw_tar:
                    payload = self._read_s0_raw_payload(path)
                elif is_host_baseline:
                    payload = extract_host_baseline_text(path.read_text(encoding="utf-8", errors="replace"), rel)
                elif is_metrics_post:
                    payload = extract_prometheus_meta_text(path.read_text(encoding="utf-8", errors="replace"), rel)
                elif is_jsonl:
                    payload = self._read_jsonl_payload(path)
                else:
                    payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError, tarfile.TarError, json.JSONDecodeError) as exc:
                code = "SECRET_SCAN_REJECTED" if "SECRET_SCAN_REJECTED" in str(exc) else "INVALID_PAYLOAD"
                blocked.append({"member_path": rel, "code": code, "detail": str(exc) if code == "INVALID_PAYLOAD" else ""})
                continue
            if (is_host_baseline or is_metrics_post) and not payload:
                ignored.append(rel)
                continue
            explicit_role = str(meta.get("role") or meta.get("artifact_role") or "").strip().lower()
            role = (
                explicit_role
                if explicit_role
                else "intel_source"
                if is_intel_tar or is_jsonl
                else "s0_preflight_summary"
                if is_raw_tar
                else "host_baseline"
                if is_host_baseline
                else "engine_metrics_meta"
                if is_metrics_post
                else self._artifact_role(path, payload, meta)
            )
            if not role:
                ignored.append(rel)
                continue
            if role == "server_info_runtime":
                payload = extract_sglang_server_info(payload, rel)
            elif role == "models_info":
                payload = extract_models_info(payload, rel)
                if not payload:
                    ignored.append(rel)
                    continue
            if contains_sensitive_material(secret_scan_view(payload)):
                blocked.append({"member_path": rel, "code": "SECRET_SCAN_REJECTED"})
                continue
            context = self._round_context(rel, payload, meta)
            payload = sanitize_evidence_payload(role, payload)
            identity_source = "manifest" if (meta.get("arm_code") or meta.get("round_code")) else "path_fallback"
            path_arm, path_round = self._round_and_arm_from_path(base, path)
            context["_identity_source"] = identity_source
            key = (
                str(context.get("campaign_id") or campaign_id or manifest.get("campaign_id") or "unassigned"),
                str(context.get("arm_code") or manifest.get("arm_code") or path_arm or "default"),
                str(context.get("round_code") or path_round),
            )
            grouped[key].append((path, payload, {**context, "_role": role}))

        if blocked:
            self.warehouse.update_batch_status(batch_id, "QUARANTINED")
            return {
                "ok": False,
                "batch_id": batch_id,
                "disposition": "QUARANTINED",
                "quarantine_object": quarantine_path.name,
                "rounds": [],
                "round_count": 0,
                "blocked": blocked,
                "ignored": ignored,
                "errors": [],
            }

        prepared: list[tuple[dict[str, Any], list[dict[str, Any]], str]] = []
        errors: list[dict[str, Any]] = []
        for (effective_campaign, arm_code, round_code), entries in sorted(grouped.items()):
            try:
                prepared.append(
                    self._prepare_round_group(
                        entries,
                        campaign_id=effective_campaign,
                        arm_code=arm_code,
                        round_code=round_code,
                        week_code=week_code,
                        resource_id=resource_id,
                        label=label,
                        batch_id=batch_id,
                    )
                )
            except Exception as exc:
                errors.append(
                    {
                        "campaign_id": effective_campaign,
                        "arm_code": arm_code,
                        "round_code": round_code,
                        "code": getattr(exc, "code", "ROUND_PREPARE_FAILED"),
                        "detail": str(exc),
                    }
                )
        if errors:
            self.warehouse.update_batch_status(batch_id, "FAILED")
            return {
                "ok": False,
                "batch_id": batch_id,
                "disposition": "RESUMED" if registered.get("disposition") == "RESUME" else "CREATED",
                "quarantine_object": quarantine_path.name,
                "rounds": [],
                "round_count": 0,
                "blocked": blocked,
                "ignored": ignored,
                "errors": errors,
            }

        try:
            stored_rounds = self.warehouse.ingest_batch(
                batch_id,
                ((round_record, all_artifacts) for round_record, all_artifacts, _scope in prepared),
                allow_artifact_upgrade=allow_artifact_upgrade,
                allow_metadata_enrichment=allow_metadata_enrichment,
            )
        except Exception as exc:
            errors.append(
                {
                    "campaign_id": campaign_id,
                    "arm_code": "",
                    "round_code": "",
                    "code": getattr(exc, "code", "ROUND_IMPORT_FAILED"),
                    "detail": str(exc),
                }
            )
            self.warehouse.update_batch_status(batch_id, "FAILED")
            return {
                "ok": False,
                "batch_id": batch_id,
                "disposition": "RESUMED" if registered.get("disposition") == "RESUME" else "CREATED",
                "quarantine_object": quarantine_path.name,
                "rounds": [],
                "round_count": 0,
                "blocked": blocked,
                "ignored": ignored,
                "errors": errors,
            }
        rounds = [
            {**dict(stored), "artifact_count": len(all_artifacts), "scope": scope}
            for stored, (_record, all_artifacts, scope) in zip(stored_rounds, prepared, strict=True)
        ]
        return {
            "ok": True,
            "batch_id": batch_id,
            "disposition": "RESUMED" if registered.get("disposition") == "RESUME" else "CREATED",
            "quarantine_object": quarantine_path.name,
            "rounds": rounds,
            "round_count": len(rounds),
            "blocked": blocked,
            "ignored": ignored,
            "errors": [],
        }

    @staticmethod
    def _manifest_index(manifest: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        index: dict[str, dict[str, Any]] = {}
        for entry in manifest.get("files") or ():
            if not isinstance(entry, dict):
                continue
            rel = str(entry.get("path") or "").lstrip("./")
            if rel:
                index[rel] = dict(entry)
        for entry in manifest.get("rounds") or ():
            if not isinstance(entry, dict):
                continue
            shared = {key: value for key, value in entry.items() if key not in {"files", "artifacts"}}
            for member in [*(entry.get("files") or ()), *(entry.get("artifacts") or ())]:
                rel = str(member.get("path") if isinstance(member, dict) else member).lstrip("./")
                if rel:
                    index[rel] = {**shared, **(dict(member) if isinstance(member, dict) else {})}
        return index

    @staticmethod
    def _artifact_role(path: Path, payload: Any, meta: Mapping[str, Any]) -> str:
        explicit = str(meta.get("role") or meta.get("artifact_role") or "").strip().lower()
        if explicit:
            return explicit
        name = path.name.lower()
        if name.startswith("perf_") or name.endswith(".perf.json"):
            return "perf_source"
        if name.startswith("intel_") or "intel" in name:
            return "intel_source"
        if name.startswith("server_info"):
            return "server_info_runtime" if is_sglang_server_info(payload) else "hw_observation"
        if "hw_observation" in name:
            return "hw_observation"
        if name.startswith("models_"):
            return "models_info"
        if name.startswith("config") or "instance_config" in name:
            return "instance_config"
        if name.startswith("stack") or "stack_version" in name:
            return "sw_stack"
        if isinstance(payload, dict) and isinstance(payload.get("stages"), list):
            return "perf_source"
        return ""

    @staticmethod
    def _read_jsonl_payload(path: Path) -> dict[str, Any]:
        records: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            if not isinstance(item, dict):
                raise ValueError("JSONL record must be an object")
            records.append(item)
        return {"suite_name": path.stem, "records": records}

    @staticmethod
    def _read_intel_tar_payload(archive_path: Path) -> dict[str, Any]:
        records: list[dict[str, Any]] = []
        manifest: dict[str, Any] = {}
        with tarfile.open(archive_path, "r:*") as tar:
            for member in tar.getmembers():
                if not member.isfile():
                    continue
                member_path = Path(member.name)
                if member_path.is_absolute() or ".." in member_path.parts:
                    raise ValueError(f"Blocked path traversal in nested archive: {member.name}")
                if member_path.suffix.lower() not in {".json", ".jsonl"}:
                    continue
                handle = tar.extractfile(member)
                if handle is None:
                    continue
                text = handle.read().decode("utf-8")
                if scan_text_for_secrets(text):
                    raise ValueError("SECRET_SCAN_REJECTED")
                if member_path.suffix.lower() == ".json":
                    parsed = json.loads(text)
                    if member_path.name.lower() == "manifest.json" and isinstance(parsed, dict):
                        manifest = parsed
                    elif isinstance(parsed, dict) and "records" in member_path.parts:
                        records.append(parsed)
                    elif isinstance(parsed, list) and "records" in member_path.parts:
                        records.extend(item for item in parsed if isinstance(item, dict))
                elif member_path.suffix.lower() == ".jsonl":
                    for line in text.splitlines():
                        if not line.strip():
                            continue
                        parsed = json.loads(line)
                        if isinstance(parsed, dict):
                            records.append(parsed)
        suites = manifest.get("suites")
        suite = "|".join(str(item) for item in suites if str(item).strip()) if isinstance(suites, list) else ""
        if "omlx" in archive_path.name.lower() and suite == "general":
            suite = INTEL_UNIFIED_SOURCE_SUITE
        suite = suite or archive_path.name.removeprefix("intel_").removesuffix(".tar.gz")
        return {"suite_name": suite, "records": records}

    @staticmethod
    def _read_s0_raw_payload(archive_path: Path) -> dict[str, Any]:
        """Reduce an untrusted S0 archive to a scanned, metadata-only vault object."""
        members: list[dict[str, Any]] = []
        s0_texts: dict[str, str] = {}
        with tarfile.open(archive_path, "r:*") as tar:
            for member in tar.getmembers():
                if not member.isfile():
                    continue
                member_path = Path(member.name)
                if member_path.is_absolute() or ".." in member_path.parts:
                    raise ValueError(f"Blocked path traversal in nested archive: {member.name}")
                handle = tar.extractfile(member)
                if handle is None:
                    continue
                raw = handle.read()
                if member.size <= 2_000_000 and member_path.suffix.lower() in {".json", ".txt", ".log", ".yaml", ".yml"}:
                    decoded = raw.decode("utf-8", errors="ignore")
                    if scan_text_for_secrets(decoded):
                        raise ValueError("SECRET_SCAN_REJECTED")
                    if member_path.name.startswith(("01_host_os", "02_numa_cgroup", "04_dcu_hysmi", "06_proc_", "07_versions_")):
                        s0_texts[member_path.as_posix()] = decoded
                members.append({"path": member_path.as_posix(), "byte_size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
        return {"member_count": len(members), "members": members, **extract_s0_bundle_metadata(s0_texts, archive_path.name)}

    @staticmethod
    def _round_and_arm_from_path(base: Path, path: Path) -> tuple[str, str]:
        return round_and_arm_from_path(base, path)

    @staticmethod
    def _round_code_from_path(base: Path, path: Path) -> str:
        return round_and_arm_from_path(base, path)[1]

    @staticmethod
    def _round_context(rel: str, payload: Any, meta: Mapping[str, Any]) -> dict[str, Any]:
        return extract_round_context(rel, payload, meta)

    def _prepare_round_group(
        self,
        entries: list[tuple[Path, Any, dict[str, Any]]],
        *,
        campaign_id: str,
        arm_code: str,
        round_code: str,
        week_code: str,
        resource_id: str,
        label: str,
        batch_id: str,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
        artifact_rows: list[dict[str, Any]] = []
        identity_sources: set[str] = set()
        context: dict[str, Any] = {
            "campaign_id": campaign_id,
            "arm_code": arm_code,
            "round_code": round_code,
        }
        _DEDICATED_META_ROLES = {"server_info_runtime", "models_info", "host_baseline", "engine_metrics_meta", "s0_preflight_summary", "instance_config", "sw_stack", "hw_observation"}
        for _path, payload, meta in sorted(entries, key=lambda item: (1 if item[2]["_role"] in _DEDICATED_META_ROLES else 0, item[2]["member_path"])):
            identity_sources.add(str(meta.get("_identity_source") or "path_fallback"))
            stored = self.vault.put_sanitized_json(
                payload,
                redaction_policy_version=self.redaction_policy_version,
            )
            artifact_rows.append(
                {
                    **dict(stored),
                    "member_path": meta["member_path"],
                    "artifact_role": meta["_role"],
                }
            )
            prefer = meta["_role"] in _DEDICATED_META_ROLES
            if isinstance(payload, dict):
                for key in ("round_scope", "started_at", "ended_at", "declared_variations_json", "spec_rank_metrics_json"):
                    if payload.get(key) not in (None, "") and key not in context:
                        context[key] = payload[key]
                if isinstance(payload.get("spec_decode_counters_json"), dict):
                    context["spec_decode_counters_json"] = merge_metadata_dict(context.get("spec_decode_counters_json") or {}, payload["spec_decode_counters_json"], prefer_overlay=prefer)
                for src_key, dst_key in (("config", "config"), ("instance_config", "config"), ("stack", "stack"), ("sw_stack", "stack"), ("hw_observation", "hw_observation"), ("server_info", "hw_observation")):
                    if isinstance(payload.get(src_key), dict) and payload[src_key]:
                        context[dst_key] = merge_metadata_dict(context.get(dst_key) or {}, payload[src_key], prefer_overlay=prefer)
            for key in ("round_scope", "started_at", "ended_at", "declared_variations_json", "spec_decode_counters_json", "spec_rank_metrics_json"):
                if meta.get(key) not in (None, ""):
                    context[key] = meta[key]
            if meta["_role"] == "instance_config" and isinstance(payload, dict):
                context["config"] = merge_metadata_dict(context.get("config") or {}, payload, prefer_overlay=True)
            elif meta["_role"] == "sw_stack" and isinstance(payload, dict):
                context["stack"] = merge_metadata_dict(context.get("stack") or {}, payload, prefer_overlay=True)
            elif meta["_role"] == "hw_observation" and isinstance(payload, dict):
                context["hw_observation"] = merge_metadata_dict(context.get("hw_observation") or {}, payload, prefer_overlay=True)

        roles = {str(row["artifact_role"]) for row in artifact_rows}
        has_perf = any(role.startswith("perf") or role == "full" for role in roles)
        has_intel = any(role.startswith("intel") or role in {"ext_intel_only", "full"} for role in roles)
        requested_scope = str(
            context.get("round_scope")
            or self.round_scope_overrides.get(f"{arm_code}:{round_code}")
            or self.round_scope_overrides.get(f"{arm_code}/{round_code}")
            or self.round_scope_overrides.get(round_code)
            or ""
        )
        if requested_scope in {"full", "perf_only", "ext_intel_only", "partial"}:
            round_scope = requested_scope
        elif has_perf and has_intel:
            round_scope = "full"
        elif has_perf:
            round_scope = "perf_only"
        elif has_intel:
            round_scope = "ext_intel_only"
        else:
            round_scope = "partial"

        descriptor_context = {
            "campaign_id": campaign_id,
            "arm_code": arm_code,
            "round_code": round_code,
            "round_scope": round_scope,
            "identity_source": "manifest" if identity_sources == {"manifest"} else "path_fallback",
            "week_code": week_code,
            "resource_id": resource_id,
            "label": label,
            "members": [
                {
                    "member_path": row["member_path"],
                    "artifact_role": row["artifact_role"],
                    "artifact_sha256": row["sha256"],
                }
                for row in artifact_rows
            ],
            "started_at": context.get("started_at"),
            "ended_at": context.get("ended_at"),
            "config": context.get("config") or context.get("instance_config") or {},
            "stack": context.get("stack") or context.get("sw_stack") or {},
            "hw_observation": context.get("hw_observation") or context.get("server_info") or {},
        }
        descriptor = self.vault.put_sanitized_json(
            descriptor_context,
            redaction_policy_version=self.redaction_policy_version,
        )
        descriptor_row = {
            **dict(descriptor),
            "member_path": "__round_context__.json",
            "artifact_role": "round_descriptor",
        }
        all_artifacts = [descriptor_row, *artifact_rows]
        descriptor_sha = str(descriptor["sha256"])

        stack = dict(descriptor_context["stack"] or {})
        stack.setdefault("engine_name", "unknown")
        stack.setdefault("engine_version", "unknown")
        stack.setdefault("version_status", "missing")
        stack["source_artifact_sha256"] = descriptor_sha
        config = dict(descriptor_context["config"] or {})
        config["source_artifact_sha256"] = descriptor_sha
        hw = dict(descriptor_context["hw_observation"] or {})
        if hw:
            hw.setdefault("server_code", str(hw.get("server_code") or resource_id or "unknown"))
            hw["source_artifact_sha256"] = descriptor_sha
            hw.setdefault("captured_at", context.get("started_at") or "")
        round_record = {
            "campaign_id": campaign_id,
            "week_code": week_code,
            "resource_id": resource_id,
            "analysis_label": label,
            "arm_code": arm_code,
            "round_code": round_code,
            "round_scope": round_scope,
            "hw_observation": hw or None,
            "stack": stack,
            "config": config,
            "source_artifact_sha256": descriptor_sha,
            "source_member_path": "__round_context__.json",
            "batch_id": batch_id,
            "importer_version": self.importer_version,
            "started_at": context.get("started_at"),
            "ended_at": context.get("ended_at"),
            "declared_variations_json": context.get("declared_variations_json") or [],
            "spec_decode_counters_json": context.get("spec_decode_counters_json") or {},
            "spec_rank_metrics_json": context.get("spec_rank_metrics_json") or [],
        }
        return round_record, all_artifacts, round_scope

class WarehouseAnalyzer:
    """Recompute versioned performance and intelligence rows from sanitized artifacts."""

    def __init__(
        self,
        warehouse: SqliteEvidenceWarehouse,
        vault: LocalEvidenceVault,
        *,
        scorer: IntelSandboxScorer | None = None,
    ) -> None:
        self.warehouse = warehouse
        self.vault = vault
        self.scorer = scorer or IntelSandboxScorer()

    def analyze_round(
        self,
        round_uid: str,
        *,
        processor_version: str = "perf-v1",
        formula_version: str = "formula-v1",
    ) -> dict[str, Any]:
        perf_rows: list[dict[str, Any]] = []
        intel_rows: list[dict[str, Any]] = []
        round_row = self.warehouse.get_round(round_uid) or {}
        round_scope = str(round_row.get("round_scope") or "partial")
        latest_by_member: dict[tuple[str, str], dict[str, Any]] = {}
        for artifact in self.warehouse.list_round_artifacts(round_uid):
            role = str(artifact.get("artifact_role") or "")
            if not self._artifact_in_scope(role, round_scope):
                continue
            key = (str(artifact.get("member_path") or ""), role)
            prev = latest_by_member.get(key)
            cand_order = (str(artifact.get("created_at") or ""), str(artifact.get("artifact_sha256") or ""))
            if prev is None or cand_order > (
                str(prev.get("created_at") or ""),
                str(prev.get("artifact_sha256") or ""),
            ):
                latest_by_member[key] = artifact
        artifacts = [latest_by_member[key] for key in sorted(latest_by_member)]
        input_shas = sorted({str(artifact["artifact_sha256"]) for artifact in artifacts})
        round_calc_key = calculation_key(
            processor_version=processor_version,
            formula_version=formula_version,
            input_shas=input_shas,
            parameters=self.scorer.analysis_parameters(),
        )
        for artifact in artifacts:
            role = str(artifact.get("artifact_role") or "")
            digest = str(artifact["artifact_sha256"])
            payload = json.loads(self.vault.read(digest).decode("utf-8"))
            if role.startswith("perf") or role == "full":
                for record in self._perf_records(payload, artifact):
                    record.update(
                        {
                            "round_uid": round_uid,
                            "calculation_key": round_calc_key,
                            "processor_version": processor_version,
                            "formula_version": formula_version,
                            "source_artifact_sha256": digest,
                        }
                    )
                    perf_rows.append(dict(self.warehouse.record_perf_stage(record)))
            if role.startswith("intel") or role in {"ext_intel_only", "full"}:
                records = self._intel_records(payload)
                scored = self.scorer.score_intel_records(records, source_sha256=digest)
                result = {
                    "round_uid": round_uid,
                    "calculation_key": round_calc_key,
                    "suite_name": str(payload.get("suite_name") if isinstance(payload, dict) else "") or role,
                    "scorer_version": scored["scorer_version"],
                    "total_count": scored["total_count"],
                    "http_ok_count": scored["http_ok_count"],
                    "passed_count": scored["passed_count"],
                    "pass_rate": scored["pass_rate"],
                    "intel_score": scored["intel_score"],
                    "coded_count": scored["coded_count"],
                    "coded_pass_rate": scored["coded_pass_rate"],
                    "truncated_count": scored["truncated_count"],
                    "empty_content_count": scored["empty_content_count"],
                    "think_tag_leak_count": scored["think_tag_leak_count"],
                    "avg_output_tokens": None,
                    "breakdown_json": {
                        "dimensions": scored["dimensions"],
                        "parity_mismatches": scored["parity_mismatches"],
                        "max_logprob_diff": scored["max_logprob_diff"],
                        "errors": scored["errors"],
                    },
                    "threshold_policy_version": scored["threshold_policy_version"],
                    "verdict": scored["verdict"],
                    "source_artifact_sha256": digest,
                }
                intel_rows.append(dict(self.warehouse.record_intel_result(result)))
        return {
            "round_uid": round_uid,
            "calculation_key": round_calc_key,
            "perf_stage_count": len(perf_rows),
            "intel_result_count": len(intel_rows),
            "perf_stages": perf_rows,
            "intel_results": intel_rows,
        }

    @staticmethod
    def _artifact_in_scope(role: str, round_scope: str) -> bool:
        normalized = role.strip().lower()
        is_perf = normalized.startswith("perf") or normalized == "full"
        is_intel = normalized.startswith("intel") or normalized in {"ext_intel_only", "full"}
        if round_scope == "perf_only":
            return is_perf
        if round_scope == "ext_intel_only":
            # Extended rounds may carry additional ablation/soak performance stages.
            return is_perf or is_intel
        return is_perf or is_intel

    @staticmethod
    def _perf_records(payload: Any, artifact: Mapping[str, Any]) -> list[dict[str, Any]]:
        if isinstance(payload, dict) and isinstance(payload.get("stages"), list):
            stages = payload["stages"]
            context = payload
        elif isinstance(payload, list):
            stages = payload
            context = {}
        else:
            stages = [payload]
            context = payload if isinstance(payload, dict) else {}
        rows: list[dict[str, Any]] = []
        for index, raw_stage in enumerate(stages):
            if not isinstance(raw_stage, dict):
                continue
            if isinstance(raw_stage.get("metrics"), Mapping):
                metrics = dict(raw_stage["metrics"])
            elif isinstance(raw_stage.get("raw_requests"), list):
                metrics = {
                    **raw_stage,
                    **metrics_from_raw_requests(raw_stage["raw_requests"], _num(raw_stage.get("wall_sec"))),
                }
            else:
                metrics = raw_stage
            ok_count = int(metrics.get("ok_count", context.get("ok_count", 0)) or 0)
            error_count = int(metrics.get("error_count", context.get("error_count", 0)) or 0)
            total_count = int(metrics.get("total_count", context.get("total_count", ok_count + error_count)) or ok_count + error_count)
            zero_count = int(metrics.get("token_events_zero_count", 0) or 0)
            if ok_count == 0:
                reliability = "insufficient"
            elif zero_count / ok_count > 0.05:
                reliability = "buffered_distorted"
            else:
                reliability = "reliable"
            rows.append(
                {
                    "suite_name": WarehouseAnalyzer._suite_name(raw_stage, context, artifact),
                    "stage_name": str(raw_stage.get("stage_name") or raw_stage.get("name") or context.get("stage_name") or f"stage-{index + 1}"),
                    "concurrency": int(raw_stage.get("concurrency") or context.get("concurrency") or 1),
                    "ok_count": ok_count,
                    "total_count": total_count,
                    "error_count": error_count,
                    "wall_sec": _num(metrics.get("wall_sec")),
                    "ttft_p50_ms": _num(metrics.get("ttft_p50_ms")),
                    "ttft_p95_ms": _num(metrics.get("ttft_p95_ms")),
                    "ttft_avg_ms": _num(metrics.get("ttft_avg_ms")),
                    "tpot_p50_ms": _num(metrics.get("tpot_p50_ms")),
                    "tpot_p95_ms": _num(metrics.get("tpot_p95_ms")),
                    "cold_ttft_avg_ms": _num(metrics.get("cold_ttft_avg_ms")),
                    "warm_ttft_p50_ms": _num(metrics.get("warm_ttft_p50_ms")),
                    "warm_tpot_p50_ms": _num(metrics.get("warm_tpot_p50_ms")),
                    "wall_tps": _num(metrics.get("wall_tps", metrics.get("agg_output_tps", metrics.get("output_tps")))),
                    "avg_prompt_tokens": _num(metrics.get("avg_prompt_tokens")),
                    "avg_output_tokens": _num(metrics.get("avg_output_tokens")),
                    "med_output_tokens": _num(metrics.get("med_output_tokens")),
                    "cache_hit_rate": _num(metrics.get("cache_hit_rate")),
                    "warm_cache_hit_rate": _num(metrics.get("warm_cache_hit_rate")),
                    "token_events_zero_count": zero_count,
                    "tpot_reliability": reliability,
                    "h1_tpot_p50_ms": _num(metrics.get("h1_tpot_p50_ms")),
                    "h2_tpot_p50_ms": _num(metrics.get("h2_tpot_p50_ms")),
                    "finish_reason_json": metrics.get("finish_reason") or metrics.get("finish_reason_json") or {},
                    "errors_summary_json": metrics.get("errors") or metrics.get("errors_summary_json") or [],
                }
            )
        return rows

    @staticmethod
    def _suite_name(raw_stage: Mapping[str, Any], context: Mapping[str, Any], artifact: Mapping[str, Any]) -> str:
        explicit = str(raw_stage.get("suite_name") or context.get("suite_name") or "").strip()
        if explicit:
            return explicit
        member = str(artifact.get("member_path") or "")
        if member and not member.startswith("__"):
            stem = Path(member).stem
            if stem.lower().startswith("perf_"):
                stem = stem[5:]
            lowered = stem.lower()
            for marker in ("coding_", "short_"):
                if marker in lowered:
                    return stem[lowered.index(marker) :]
            for marker in ("ablation", "soak"):
                if marker in lowered:
                    return marker
            if stem:
                return stem
        return str(context.get("profile") or artifact.get("artifact_role") or "perf")

    @staticmethod
    def _intel_records(payload: Any) -> list[Mapping[str, Any]]:
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        if isinstance(payload, dict):
            records = payload.get("records") or payload.get("results")
            if isinstance(records, list):
                return [item for item in records if isinstance(item, dict)]
            return [payload]
        return []

def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
