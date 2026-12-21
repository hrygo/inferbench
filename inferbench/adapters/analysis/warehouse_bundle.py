"""Zone B importer from manifest-driven bundles into sanitized evidence and SQLite warehouse."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from inferbench.adapters.analysis.bundle_ingestor import BundleIngestor
from inferbench.adapters.analysis.intel_scorer import IntelSandboxScorer
from inferbench.adapters.storage.evidence_vault import (
    DEFAULT_REDACTION_POLICY_VERSION,
    LocalEvidenceVault,
    contains_sensitive_material,
)
from inferbench.adapters.storage.warehouse_sqlite import SqliteEvidenceWarehouse
from inferbench.domain.evidence import calculation_key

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
    ) -> None:
        self.warehouse = warehouse
        self.vault = vault
        self.importer_version = importer_version
        self.redaction_policy_version = redaction_policy_version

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
    ) -> dict[str, Any]:
        archive_path = Path(archive).resolve()
        archive_bytes = archive_path.read_bytes()
        quarantine_path = self.vault.quarantine_bytes(archive_bytes)
        ingested = BundleIngestor().ingest(archive_path, work_dir=Path(work_dir))
        base = ingested.extracted_dir
        manifest = dict(ingested.manifest or {})
        metadata = self._manifest_index(manifest)
        manifest_path = base / "manifest.json"
        manifest_sha = (
            hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            if manifest_path.is_file()
            else hashlib.sha256(json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        )
        registered = self.warehouse.register_batch(
            {
                "batch_id": batch_id,
                "source_archive_sha256": hashlib.sha256(archive_bytes).hexdigest(),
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

        grouped: dict[tuple[str, str, str], list[tuple[Path, dict[str, Any], dict[str, Any]]]] = defaultdict(list)
        blocked: list[dict[str, Any]] = []
        ignored: list[str] = []
        for path in sorted(base.rglob("*.json")):
            if path.name in {"manifest.json", "experiment.json", "run.json"}:
                continue
            rel = path.relative_to(base).as_posix()
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                blocked.append({"member_path": rel, "code": "INVALID_JSON", "detail": str(exc)})
                continue
            meta = dict(metadata.get(rel) or {})
            role = self._artifact_role(path, payload, meta)
            if not role:
                ignored.append(rel)
                continue
            if contains_sensitive_material(payload):
                blocked.append({"member_path": rel, "code": "SECRET_SCAN_REJECTED"})
                continue
            context = self._round_context(rel, payload, meta)
            key = (
                str(context.get("campaign_id") or campaign_id or manifest.get("campaign_id") or "unassigned"),
                str(context.get("arm_code") or manifest.get("arm_code") or "default"),
                str(context.get("round_code") or self._round_code_from_path(base, path)),
            )
            grouped[key].append((path, payload, {**context, "_role": role}))

        rounds: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for (effective_campaign, arm_code, round_code), entries in sorted(grouped.items()):
            try:
                report = self._ingest_round_group(
                    entries,
                    campaign_id=effective_campaign,
                    arm_code=arm_code,
                    round_code=round_code,
                    week_code=week_code,
                    resource_id=resource_id,
                    label=label,
                    batch_id=batch_id,
                    blocked_count=len(blocked),
                )
                rounds.append(report)
            except Exception as exc:  # each round is one atomic transaction; keep an audit report
                errors.append(
                    {
                        "campaign_id": effective_campaign,
                        "arm_code": arm_code,
                        "round_code": round_code,
                        "code": getattr(exc, "code", "ROUND_IMPORT_FAILED"),
                        "detail": str(exc),
                    }
                )
        self.warehouse.update_batch_status(batch_id, "FAILED" if errors else "COMMITTED")
        return {
            "ok": not errors,
            "batch_id": batch_id,
            "disposition": "RESUMED" if registered.get("disposition") == "RESUME" else "CREATED",
            "quarantine_object": quarantine_path.name,
            "rounds": rounds,
            "round_count": len(rounds),
            "blocked": blocked,
            "ignored": ignored,
            "errors": errors,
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
        if name.startswith("server_info") or "hw_observation" in name:
            return "hw_observation"
        if name.startswith("config") or "instance_config" in name:
            return "instance_config"
        if name.startswith("stack") or "stack_version" in name:
            return "sw_stack"
        if isinstance(payload, dict) and isinstance(payload.get("stages"), list):
            return "perf_source"
        return ""

    @staticmethod
    def _round_code_from_path(base: Path, path: Path) -> str:
        relative = path.relative_to(base)
        if len(relative.parts) >= 2:
            return relative.parent.name or path.stem
        return path.stem

    @staticmethod
    def _round_context(rel: str, payload: Any, meta: Mapping[str, Any]) -> dict[str, Any]:
        context: dict[str, Any] = {}
        for source in (meta, payload if isinstance(payload, dict) else {}):
            for key in (
                "campaign_id", "arm_code", "round_code", "round_scope", "suite_name",
                "stage_name", "concurrency", "processor_version", "formula_version",
                "started_at", "ended_at", "declared_variations_json", "spec_decode_counters_json",
                "spec_rank_metrics_json",
            ):
                if source.get(key) not in (None, ""):
                    context[key] = source[key]
        context["member_path"] = rel
        return context

    def _ingest_round_group(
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
        blocked_count: int,
    ) -> dict[str, Any]:
        artifact_rows: list[dict[str, Any]] = []
        context: dict[str, Any] = {
            "campaign_id": campaign_id,
            "arm_code": arm_code,
            "round_code": round_code,
        }
        for _path, payload, meta in entries:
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
            if isinstance(payload, dict):
                for key in (
                    "round_scope",
                    "started_at",
                    "ended_at",
                    "declared_variations_json",
                    "spec_decode_counters_json",
                    "spec_rank_metrics_json",
                ):
                    if payload.get(key) not in (None, "") and key not in context:
                        context[key] = payload[key]
                for key in ("config", "instance_config", "stack", "sw_stack", "hw_observation", "server_info"):
                    if isinstance(payload.get(key), dict):
                        context[key] = payload[key]
            for key in (
                "round_scope",
                "started_at",
                "ended_at",
                "declared_variations_json",
                "spec_decode_counters_json",
                "spec_rank_metrics_json",
            ):
                if meta.get(key) not in (None, ""):
                    context[key] = meta[key]
            if meta["_role"] == "instance_config" and isinstance(payload, dict):
                context["config"] = payload
            elif meta["_role"] == "sw_stack" and isinstance(payload, dict):
                context["stack"] = payload
            elif meta["_role"] == "hw_observation" and isinstance(payload, dict):
                context["hw_observation"] = payload

        roles = {str(row["artifact_role"]) for row in artifact_rows}
        requested_scope = str(context.get("round_scope") or "")
        if blocked_count:
            round_scope = "partial"
        elif requested_scope in {"full", "perf_only", "ext_intel_only", "partial"}:
            round_scope = requested_scope
        elif roles == {"perf_source"}:
            round_scope = "perf_only"
        elif roles == {"intel_source"}:
            round_scope = "ext_intel_only"
        else:
            round_scope = "partial"

        descriptor_context = {
            "campaign_id": campaign_id,
            "arm_code": arm_code,
            "round_code": round_code,
            "round_scope": round_scope,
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
        stored_round = self.warehouse.ingest_round(round_record, all_artifacts)
        return {**stored_round, "artifact_count": len(all_artifacts), "scope": round_scope}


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
        for artifact in self.warehouse.list_round_artifacts(round_uid):
            role = str(artifact.get("artifact_role") or "")
            if role not in {"perf_source", "perf_only", "full", "intel_source", "ext_intel_only"}:
                continue
            digest = str(artifact["artifact_sha256"])
            payload = json.loads(self.vault.read(digest).decode("utf-8"))
            if role.startswith("perf") or role == "full":
                for record in self._perf_records(payload, artifact):
                    record.update(
                        {
                            "round_uid": round_uid,
                            "processor_version": processor_version,
                            "formula_version": formula_version,
                            "source_artifact_sha256": digest,
                        }
                    )
                    record["calculation_key"] = calculation_key(
                        processor_version=processor_version,
                        formula_version=formula_version,
                        input_shas=[digest],
                        parameters={
                            "suite_name": record["suite_name"],
                            "stage_name": record["stage_name"],
                            "concurrency": record["concurrency"],
                        },
                    )
                    perf_rows.append(dict(self.warehouse.record_perf_stage(record)))
            if role.startswith("intel") or role in {"ext_intel_only", "full"}:
                records = self._intel_records(payload)
                scored = self.scorer.score_intel_records(records, source_sha256=digest)
                result = {
                    "round_uid": round_uid,
                    "calculation_key": scored["calculation_key"],
                    "suite_name": str(payload.get("suite_name") if isinstance(payload, dict) else "") or role,
                    "scorer_version": scored["scorer_version"],
                    "total_count": scored["total_count"],
                    "http_ok_count": scored["http_ok_count"],
                    "passed_count": scored["passed_count"],
                    "pass_rate": scored["pass_rate"],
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
        return {"round_uid": round_uid, "perf_stage_count": len(perf_rows), "intel_result_count": len(intel_rows), "perf_stages": perf_rows, "intel_results": intel_rows}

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
            metrics = raw_stage.get("metrics") if isinstance(raw_stage.get("metrics"), dict) else raw_stage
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
                    "suite_name": str(raw_stage.get("suite_name") or context.get("suite_name") or artifact.get("artifact_role") or "perf"),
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
