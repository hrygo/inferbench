"""InferBench exporter for the versioned ``tuning-run-ingest/v1`` contract.

This adapter never imports an external ledger application. It preserves atomic-experiment
insights and exports the same contract through a standard JSON file or a configured
external ledger endpoint (set ``portal_url``). Validation, dry-run and idempotent
storage remain the responsibility of the receiving ledger system.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from inferbench.ports.analysis import IngestedBundle

CONTRACT_VERSION = "tuning-run-ingest/v1"
_ALLOWED_RUN_TYPES = frozenset({"baseline", "candidate", "retest", "rollback_verify"})
_PORTAL_IMPORT_PATH = "/api/tuning/flexible-import"
_ATOMIC_INSIGHT_KEYS = (
    "cold_vs_warm_speedup",
    "single_stream_tps_max",
    "best_goodput_rps",
    "bg_decode_itl_p95_ms",
    "burst_prefill_ttft_p95_ms",
    "tool_call_valid_rate",
)


def canonical_json_bytes(value: Any) -> bytes:
    """Serialize contract JSON deterministically for checksums."""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _safe_filename_token(value: str) -> str:
    token = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip()).strip("._")
    return token or "run"


def _optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _optional_int(value: Any) -> int | None:
    number = _optional_float(value)
    return int(round(number)) if number is not None else None


def _flatten_run_metrics(summary: Any) -> dict[str, Any]:
    """Map a run summary to flat metrics while preserving atomic-experiment insights."""
    flat: dict[str, Any] = dict(summary) if isinstance(summary, dict) else {}
    stages = flat.get("stages")
    if flat.get("ttft_p95_ms") is None and isinstance(stages, list):
        stage_metrics = [
            stage.get("metrics")
            for stage in stages
            if isinstance(stage, dict) and isinstance(stage.get("metrics"), dict) and stage.get("metrics")
        ]
        if stage_metrics:
            ttft_values = [
                value
                for metrics in stage_metrics
                if (value := _optional_float(metrics.get("ttft_p95_ms"))) is not None
            ]
            tpot_values = [
                value
                for metrics in stage_metrics
                if (value := _optional_float(metrics.get("tpot_p95_ms"))) is not None
            ]
            tps_values = [
                value
                for metrics in stage_metrics
                if (
                    value := _optional_float(
                        metrics.get("agg_output_tps")
                        if metrics.get("agg_output_tps") is not None
                        else metrics.get("output_tps")
                    )
                )
                is not None
            ]
            if ttft_values:
                flat["ttft_p95_ms"] = max(ttft_values)
            if tpot_values:
                flat["tpot_p95_ms"] = max(tpot_values)
            if tps_values:
                flat["agg_output_tps"] = round(sum(tps_values) / len(tps_values), 3)

            for field in ("ok_count", "error_count"):
                if field not in flat:
                    counts = [
                        count
                        for metrics in stage_metrics
                        if (count := _optional_int(metrics.get(field))) is not None
                    ]
                    flat[field] = sum(counts)

    raw_insights = flat.get("atomic_insights")
    atomic_insights: dict[str, Any] = {}
    if isinstance(raw_insights, dict):
        for key in _ATOMIC_INSIGHT_KEYS:
            if raw_insights.get(key) is not None:
                atomic_insights[key] = raw_insights[key]
        if isinstance(raw_insights.get("goodput_stages"), list) and raw_insights["goodput_stages"]:
            atomic_insights["goodput_stages"] = raw_insights["goodput_stages"]
    if atomic_insights:
        flat["atomic_insights"] = atomic_insights
        for key in _ATOMIC_INSIGHT_KEYS:
            if key in atomic_insights and key not in flat:
                flat[key] = atomic_insights[key]
    return flat


def build_tuning_run_ingest_documents(
    bundle: IngestedBundle,
    *,
    resource_id: str = "node:node-4",
) -> list[dict[str, Any]]:
    """Build immutable per-run documents with source, dedupe key and checksums."""
    normalized_resource = str(resource_id or "").strip()
    if not normalized_resource:
        raise ValueError("resource_id 不能为空")

    manifest = bundle.manifest if isinstance(bundle.manifest, dict) else {}
    export_id = str(manifest.get("export_id") or "").strip()
    documents: list[dict[str, Any]] = []

    for run_doc in bundle.runs:
        if not isinstance(run_doc, dict):
            continue
        run_obj = run_doc.get("run") if isinstance(run_doc.get("run"), dict) else run_doc
        source_run_id = str(run_obj.get("run_id") or "").strip()
        if not source_run_id:
            continue

        raw_payload_bytes = canonical_json_bytes(run_doc)
        source_name = f"inferbench_{_safe_filename_token(source_run_id)}.json"
        dedupe_key = f"inferbench:{source_run_id}"
        raw_run_type = str(run_obj.get("run_type") or "candidate").strip().lower()
        run_type = raw_run_type if raw_run_type in _ALLOWED_RUN_TYPES else "candidate"
        provenance = {
            "source_format": str(bundle.format_kind or "inferbench"),
            "source_name": bundle.source_path.name,
            "extractor": "inferbench.tuning-run-ingest/v1",
            "schema_hint": CONTRACT_VERSION,
            "mapping_notes": f"source_run_id={source_run_id}; dedupe_key={dedupe_key}",
            "assumptions": ([f"bundle_export_id={export_id}"] if export_id else []),
        }
        document: dict[str, Any] = {
            "contract_version": CONTRACT_VERSION,
            "source": "inferbench",
            "source_run_id": source_run_id,
            "dedupe_key": dedupe_key,
            "resource_id": normalized_resource,
            "run_type": run_type,
            "title": f"inferbench 导入: {run_obj.get('experiment_id') or source_run_id}",
            "metrics": _flatten_run_metrics(run_obj.get("summary")),
            "workload_spec": {
                "inferbench_run_id": source_run_id,
                "inferbench_dedupe_key": dedupe_key,
                "inferbench_contract_version": CONTRACT_VERSION,
                "load_mode": str(run_obj.get("load_mode") or "remote"),
                "engine": str(run_obj.get("engine") or "httpx"),
            },
            "raw_payload_ref": {
                "sha256": hashlib.sha256(raw_payload_bytes).hexdigest(),
                "byte_size": len(raw_payload_bytes),
                "encoding": "canonical-json",
                "source_name": source_name,
                "artifact_kind": "bench_parity_json",
            },
            "raw_payload": run_doc,
            "extraction_provenance": provenance,
        }
        document["document_sha256"] = hashlib.sha256(canonical_json_bytes(document)).hexdigest()
        documents.append(document)
    return documents


def _document_summary(document: dict[str, Any]) -> dict[str, Any]:
    return {
        "source_run_id": document["source_run_id"],
        "dedupe_key": document["dedupe_key"],
        "document_sha256": document["document_sha256"],
    }


class TuningLedgerBridge:
    """Exports IngestedBundle as contract JSON or posts it to the portal endpoint."""

    def __init__(
        self,
        *,
        portal_url: str = "",
        portal_token: str = "",
        timeout_sec: float = 15.0,
    ) -> None:
        self._portal_url = str(portal_url or "").strip()
        self._portal_token = str(portal_token or "").strip()
        self._timeout_sec = max(0.1, float(timeout_sec))

    def sync_bundle(
        self,
        bundle: IngestedBundle,
        *,
        dry_run: bool = False,
        file_path: Path | None = None,
        resource_id: str = "node:node-4",
    ) -> dict[str, Any]:
        documents = build_tuning_run_ingest_documents(bundle, resource_id=resource_id)
        manifest = bundle.manifest if isinstance(bundle.manifest, dict) else {}
        generated_at = str(manifest.get("generated_at") or "").strip() or datetime.now(
            timezone.utc
        ).isoformat(timespec="seconds")
        envelope = {
            "contract_version": CONTRACT_VERSION,
            "producer": {
                "system": "inferbench",
                "bundle_format": bundle.format_kind,
                "source_name": bundle.source_path.name,
                "export_id": str(manifest.get("export_id") or ""),
                "generated_at": generated_at,
            },
            "documents": documents,
        }
        summaries = [_document_summary(document) for document in documents]
        if self._portal_url:
            return self._post_to_portal(envelope, summaries, dry_run=dry_run)
        if file_path is None:
            raise ValueError("离线台账回流需要提供 file_path（tuning-run-ingest/v1 JSON 输出路径）")
        return self._write_contract_file(envelope, summaries, Path(file_path), dry_run=dry_run)

    @staticmethod
    def _write_contract_file(
        envelope: dict[str, Any],
        summaries: list[dict[str, Any]],
        target: Path,
        *,
        dry_run: bool,
    ) -> dict[str, Any]:
        payload = (json.dumps(envelope, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        file_sha256 = hashlib.sha256(payload).hexdigest()
        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(prefix=".tuning-run-ingest-", suffix=".json", dir=str(target.parent))
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                os.replace(temp_name, target)
            except Exception:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass
                raise
        return {
            "ok": True,
            "contract_version": CONTRACT_VERSION,
            "mode": "contract_file",
            "dry_run": dry_run,
            "written": not dry_run,
            "storage_target": {"kind": "file", "path": str(target)},
            "document_count": len(summaries),
            "exported_count": len(summaries),
            "documents": summaries,
            "contract_file_sha256": file_sha256,
        }

    def _portal_endpoint(self) -> str:
        base = self._portal_url.rstrip("/")
        return base if base.endswith(_PORTAL_IMPORT_PATH) else f"{base}{_PORTAL_IMPORT_PATH}"

    def _post_to_portal(
        self,
        envelope: dict[str, Any],
        summaries: list[dict[str, Any]],
        *,
        dry_run: bool,
    ) -> dict[str, Any]:
        endpoint = self._portal_endpoint()
        body = {**envelope, "dry_run": dry_run}
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._portal_token:
            headers["Authorization"] = f"Bearer {self._portal_token}"
        request = Request(
            endpoint,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        status = 0
        response_body: Any = {}
        transport_error = ""
        try:
            with urlopen(request, timeout=self._timeout_sec) as response:  # noqa: S310 - configured portal URL
                status = int(getattr(response, "status", 200))
                raw_response = response.read()
        except HTTPError as exc:
            status = int(exc.code)
            raw_response = exc.read()
        except URLError as exc:
            transport_error = str(exc.reason)
            raw_response = b""
        if raw_response:
            try:
                response_body = json.loads(raw_response.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                response_body = {"detail": raw_response.decode("utf-8", errors="replace")}

        portal_ok = status == 200 and isinstance(response_body, dict) and response_body.get("ok") is not False
        report: dict[str, Any] = {
            "ok": portal_ok,
            "contract_version": CONTRACT_VERSION,
            "mode": "portal_http",
            "dry_run": dry_run,
            "storage_target": {"kind": "portal_http"},
            "document_count": len(summaries),
            "documents": summaries,
            "http_status": status,
        }
        if transport_error:
            report["error_type"] = "transport_error"
            report["error"] = transport_error
        elif not portal_ok and isinstance(response_body, dict):
            report["error_type"] = "http_error" if status != 200 else "invalid_contract"
            report["error"] = str(response_body.get("detail") or response_body.get("error") or response_body)
        if isinstance(response_body, dict) and response_body:
            report["portal_response"] = response_body
            for count_field in (
                "imported_count",
                "would_import_count",
                "skipped_idempotent_count",
                "invalid_count",
            ):
                if count_field in response_body:
                    report[count_field] = response_body[count_field]
        return report
