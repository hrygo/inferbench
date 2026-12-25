"""Immutable ``tuning-evidence-publication/v2`` builder and transport."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from inferbench.adapters.ledger.study_adoption import (
    PublishResult as PublishResult,
)
from inferbench.adapters.ledger.study_adoption import (
    build_study_adoption_document as build_study_adoption_document,
)
from inferbench.adapters.ledger.study_adoption import (
    clear_study_publication_receipts as clear_study_publication_receipts,
)
from inferbench.adapters.ledger.study_adoption import (
    publish_study_adoption as publish_study_adoption,
)
from inferbench.adapters.ledger.study_adoption import (
    publish_study_rollback as publish_study_rollback,
)
from inferbench.adapters.ledger.study_adoption import (
    rollback_study_adoption as rollback_study_adoption,
)
from inferbench.adapters.storage.evidence_vault import (
    contains_internal_identifier,
    contains_sensitive_material,
)
from inferbench.adapters.storage.warehouse_sqlite import SqliteEvidenceWarehouse
from inferbench.domain.evidence import (
    PUBLICATION_CONTRACT_VERSION,
    PUBLICATION_MAX_BYTES,
    canonical_json_bytes,
    publication_document_sha256,
    publication_size_bytes,
)

CONTRACT_VERSION = PUBLICATION_CONTRACT_VERSION
PORTAL_PATH = "/api/tuning/evidence-publications/v2"
_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_EVIDENCE_REF_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_GATE_STATES = frozenset({"PASS", "CONDITIONAL", "FAIL", "INCONCLUSIVE"})
_QUALITY_VERDICTS = frozenset({"PASS", "EQUIVALENT", "WARN", "FAIL", "INCONCLUSIVE"})
_RELIABILITY = frozenset({"reliable", "buffered_distorted", "insufficient"})
COMPARISON_MIN_SAMPLES = 8

_TOP_KEYS = frozenset(
    {
        "contract_version",
        "producer",
        "publication_id",
        "campaign_id",
        "summary_revision",
        "supersedes_summary_sha256",
        "dedupe_key",
        "week_code",
        "resource_id",
        "stage",
        "baseline_spec_summary",
        "candidate_spec_summary",
        "comparisons",
        "quality_results",
        "technical_gate",
        "risk_flags",
        "references",
        "document_sha256",
    }
)
_SPEC_KEYS = frozenset({"arm_code", "round_uids", "engine", "topology", "server_code"})
_COMPARISON_KEYS = frozenset(
    {
        "metric_code",
        "scenario_key",
        "unit",
        "aggregation",
        "baseline",
        "candidate",
        "delta",
        "delta_pct",
        "baseline_n",
        "candidate_n",
        "reliability",
        "evidence_refs",
    }
)
_QUALITY_KEYS = frozenset(
    {
        "suite_code",
        "scorer_version",
        "total_count",
        "http_ok_count",
        "passed_count",
        "pass_rate",
        "verdict",
        "threshold_policy_version",
        "evidence_ref",
    }
)
_EMBEDDED_PATH_RE = re.compile(
    r"(?i)(?:file://|(?<![\w:</])(?:~?/|\.\.?/|[A-Za-z]:\\|(?:var|Users|home|tmp|private|mnt|opt)/)[^\s\"']+)"
)


class PublicationValidationError(ValueError):
    """Strict v2 contract validation failure."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("CONTRACT_INVALID: " + ", ".join(errors[:8]))

    def to_payload(self) -> dict[str, Any]:
        return {"ok": False, "error_code": "CONTRACT_INVALID", "errors": self.errors}


class PublicationIncomplete(RuntimeError):
    code = "PUBLICATION_INCOMPLETE"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _unknown_fields(value: Any, allowed: frozenset[str], path: str) -> list[str]:
    if not isinstance(value, Mapping):
        return [f"INVALID_TYPE:{path}"]
    return [f"UNKNOWN_FIELD:{path}.{key}" for key in sorted(set(value) - allowed)]


def _local_path(value: Any, path: str = "$") -> list[str]:
    if isinstance(value, Mapping):
        out: list[str] = []
        for key, item in value.items():
            out.extend(_local_path(item, f"{path}.{key}"))
        return out
    if isinstance(value, list):
        out = []
        for index, item in enumerate(value):
            out.extend(_local_path(item, f"{path}[{index}]"))
        return out
    if isinstance(value, str) and (
        value.startswith("/") or value.startswith("var/") or bool(_EMBEDDED_PATH_RE.search(value))
    ):
        return [f"LOCAL_PATH_FORBIDDEN:{path}"]
    return []


def validate_publication_document(document: Any) -> list[str]:
    """Validate v2 types, enums, size, hash, safety and field ownership."""
    errors = _unknown_fields(document, _TOP_KEYS, "document")
    if not isinstance(document, Mapping):
        return errors or ["DOCUMENT_NOT_OBJECT"]
    if document.get("contract_version") != CONTRACT_VERSION:
        errors.append("CONTRACT_VERSION_UNSUPPORTED")
    producer = document.get("producer")
    errors.extend(
        _unknown_fields(producer, frozenset({"instance_id", "warehouse_schema_version", "generated_at"}), "producer")
    )
    if not isinstance(producer, Mapping):
        errors.append("INVALID_PRODUCER")
    else:
        for key in ("instance_id", "warehouse_schema_version", "generated_at"):
            if not isinstance(producer.get(key), str) or not str(producer.get(key)).strip():
                errors.append(f"MISSING_PRODUCER_{key.upper()}")
    for key in ("publication_id", "campaign_id", "dedupe_key", "week_code", "resource_id", "stage"):
        if not isinstance(document.get(key), str) or not str(document.get(key)).strip():
            errors.append(f"MISSING_{key.upper()}")
    revision = document.get("summary_revision")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        errors.append("INVALID_SUMMARY_REVISION")
    supersedes = document.get("supersedes_summary_sha256")
    if not isinstance(supersedes, str) or (supersedes and not _HEX_RE.fullmatch(supersedes)):
        errors.append("INVALID_SUPERSEDES_SHA256")
    if isinstance(revision, int) and revision > 1 and not supersedes:
        errors.append("MISSING_SUPERSEDES_SHA256")
    producer_id = str((producer or {}).get("instance_id") or "") if isinstance(producer, Mapping) else ""
    campaign_id = str(document.get("campaign_id") or "")
    if producer_id and campaign_id and document.get("dedupe_key") != f"inferbench:{producer_id}:{campaign_id}":
        errors.append("INVALID_DEDUPE_KEY")
    for key in ("baseline_spec_summary", "candidate_spec_summary"):
        spec = document.get(key)
        errors.extend(_unknown_fields(spec, _SPEC_KEYS, key))
        if isinstance(spec, Mapping):
            if not isinstance(spec.get("arm_code"), str) or not spec.get("arm_code"):
                errors.append(f"INVALID_{key.upper()}_ARM_CODE")
            round_uids = spec.get("round_uids")
            if (
                not isinstance(round_uids, list)
                or not round_uids
                or not all(isinstance(x, str) and _HEX_RE.fullmatch(x) for x in round_uids)
            ):
                errors.append(f"INVALID_{key.upper()}_ROUND_UIDS")
            for field in ("engine", "topology", "server_code"):
                if not isinstance(spec.get(field), str) or not spec.get(field):
                    errors.append(f"MISSING_{key.upper()}_{field.upper()}")

    comparisons = document.get("comparisons")
    if not isinstance(comparisons, list) or not 1 <= len(comparisons) <= 12:
        errors.append("INVALID_COMPARISONS")
    else:
        for index, item in enumerate(comparisons):
            path = f"comparisons[{index}]"
            errors.extend(_unknown_fields(item, _COMPARISON_KEYS, path))
            if not isinstance(item, Mapping):
                continue
            for key in ("metric_code", "scenario_key", "unit", "aggregation"):
                if not isinstance(item.get(key), str) or not item.get(key):
                    errors.append(f"MISSING:{path}.{key}")
            for key in ("baseline", "candidate", "delta"):
                if not isinstance(item.get(key), (int, float)) or isinstance(item.get(key), bool):
                    errors.append(f"INVALID_NUMBER:{path}.{key}")
            if item.get("delta_pct") is not None and not isinstance(item.get("delta_pct"), (int, float)):
                errors.append(f"INVALID_NUMBER:{path}.delta_pct")
            for key in ("baseline_n", "candidate_n"):
                if not isinstance(item.get(key), int) or isinstance(item.get(key), bool) or item.get(key) < 0:
                    errors.append(f"INVALID_COUNT:{path}.{key}")
            if item.get("reliability") not in _RELIABILITY:
                errors.append(f"INVALID_RELIABILITY:{path}")
            elif item.get("reliability") == "reliable":
                baseline_n = item.get("baseline_n")
                candidate_n = item.get("candidate_n")
                if (
                    isinstance(baseline_n, int)
                    and not isinstance(baseline_n, bool)
                    and isinstance(candidate_n, int)
                    and not isinstance(candidate_n, bool)
                    and min(baseline_n, candidate_n) < COMPARISON_MIN_SAMPLES
                ):
                    errors.append(f"DQ_SAMPLE_SIZE_BELOW_MINIMUM:{path}")
            if item.get("reliability") != "reliable" and item.get("delta_pct") is not None:
                errors.append(f"NON_RELIABLE_DELTA_PCT:{path}")
            refs = item.get("evidence_refs")
            if (
                not isinstance(refs, list)
                or not refs
                or not all(isinstance(x, str) and _EVIDENCE_REF_RE.fullmatch(x) for x in refs)
            ):
                errors.append(f"INVALID_EVIDENCE_REFS:{path}")

    quality = document.get("quality_results")
    if not isinstance(quality, list):
        errors.append("INVALID_QUALITY_RESULTS")
    else:
        for index, item in enumerate(quality):
            path = f"quality_results[{index}]"
            errors.extend(_unknown_fields(item, _QUALITY_KEYS, path))
            if not isinstance(item, Mapping):
                continue
            for key in ("suite_code", "scorer_version", "threshold_policy_version"):
                if not isinstance(item.get(key), str) or not item.get(key):
                    errors.append(f"MISSING:{path}.{key}")
            total = item.get("total_count")
            ok = item.get("http_ok_count")
            passed = item.get("passed_count")
            if not all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in (total, ok, passed)):
                errors.append(f"INVALID_COUNTS:{path}")
            elif ok > total or passed > total:
                errors.append(f"COUNT_OUT_OF_RANGE:{path}")
            elif passed > ok:
                errors.append(f"DQ4_PASSED_EXCEEDS_HTTP_OK:{path}")
            rate = item.get("pass_rate")
            if rate is not None and not (isinstance(rate, (int, float)) and 0 <= rate <= 1):
                errors.append(f"INVALID_PASS_RATE:{path}")
            elif (
                rate is not None
                and isinstance(total, int)
                and not isinstance(total, bool)
                and total > 0
                and isinstance(passed, int)
                and not isinstance(passed, bool)
                and abs(float(rate) - passed / total) > 1e-4
            ):
                errors.append(f"DQ4_PASS_RATE_NOT_FROM_PASSED_COUNT:{path}")
            if item.get("verdict") not in _QUALITY_VERDICTS:
                errors.append(f"INVALID_VERDICT:{path}")
            if not isinstance(item.get("evidence_ref"), str) or not _EVIDENCE_REF_RE.fullmatch(item["evidence_ref"]):
                errors.append(f"INVALID_EVIDENCE_REF:{path}")

    gate = document.get("technical_gate")
    errors.extend(_unknown_fields(gate, frozenset({"status", "policy_version", "findings"}), "technical_gate"))
    if isinstance(gate, Mapping):
        if gate.get("status") not in _GATE_STATES:
            errors.append("INVALID_TECHNICAL_GATE_STATUS")
        if not isinstance(gate.get("policy_version"), str) or not gate.get("policy_version"):
            errors.append("MISSING_GATE_POLICY_VERSION")
        findings = gate.get("findings")
        if not isinstance(findings, list):
            errors.append("INVALID_GATE_FINDINGS")
        else:
            for index, finding in enumerate(findings):
                path = f"technical_gate.findings[{index}]"
                errors.extend(_unknown_fields(finding, frozenset({"code", "severity", "blocking"}), path))
                if isinstance(finding, Mapping) and (
                    not isinstance(finding.get("code"), str)
                    or finding.get("severity") not in {"P0", "P1", "P2", "P3"}
                    or not isinstance(finding.get("blocking"), bool)
                ):
                    errors.append(f"INVALID_FINDING:{path}")
    risks = document.get("risk_flags")
    if not isinstance(risks, list):
        errors.append("INVALID_RISK_FLAGS")
    else:
        for index, risk in enumerate(risks):
            path = f"risk_flags[{index}]"
            errors.extend(
                _unknown_fields(risk, frozenset({"severity", "code", "summary", "blocking", "evidence_ref"}), path)
            )
            if isinstance(risk, Mapping) and (
                risk.get("severity") not in {"P0", "P1", "P2", "P3"}
                or not isinstance(risk.get("code"), str)
                or not isinstance(risk.get("summary"), str)
                or not isinstance(risk.get("blocking"), bool)
                or not isinstance(risk.get("evidence_ref"), str)
                or not _EVIDENCE_REF_RE.fullmatch(risk.get("evidence_ref") or "")
            ):
                errors.append(f"INVALID_RISK_FLAG:{path}")
    refs = document.get("references")
    errors.extend(_unknown_fields(refs, frozenset({"report_artifact_sha256", "evidence_refs"}), "references"))
    if isinstance(refs, Mapping):
        report_sha = refs.get("report_artifact_sha256")
        if not isinstance(report_sha, str) or (report_sha and not _HEX_RE.fullmatch(report_sha)):
            errors.append("INVALID_REPORT_ARTIFACT_SHA256")
        evidence_refs = refs.get("evidence_refs")
        if not isinstance(evidence_refs, list) or not all(
            isinstance(x, str) and _EVIDENCE_REF_RE.fullmatch(x) for x in evidence_refs
        ):
            errors.append("INVALID_REFERENCES_EVIDENCE_REFS")
    declared = document.get("document_sha256")
    if not isinstance(declared, str) or not _HEX_RE.fullmatch(declared):
        errors.append("INVALID_DOCUMENT_SHA256")
    else:
        try:
            actual = publication_document_sha256(document)
        except ValueError:
            errors.append("DOCUMENT_NOT_CANONICAL_JSON")
        else:
            if actual != declared:
                errors.append("DOCUMENT_SHA256_MISMATCH")
    try:
        if publication_size_bytes(document) > PUBLICATION_MAX_BYTES:
            errors.append("PAYLOAD_TOO_LARGE")
    except ValueError:
        errors.append("DOCUMENT_NOT_CANONICAL_JSON")
    if contains_sensitive_material(document):
        errors.append("SECRET_MATERIAL_REJECTED")
    if contains_internal_identifier(document):
        errors.append("INTERNAL_IDENTIFIER_FORBIDDEN")
    errors.extend(_local_path(document))
    return sorted(set(errors))


def _ref(sha256: str) -> str:
    return f"sha256:{sha256}"


def _arm_spec(arm: Mapping[str, Any], warehouse: SqliteEvidenceWarehouse) -> dict[str, Any]:
    rounds = [warehouse.describe_round(str(item["round_uid"])) for item in arm.get("rounds") or []]
    rounds = [item for item in rounds if item]
    if not rounds:
        raise PublicationIncomplete(f"no rounds for arm {arm.get('arm_code')}")
    first = rounds[0]
    engine = f"{first.get('engine_name') or 'unknown'} {first.get('engine_version') or ''}".strip()
    topology = f"TP{first.get('tp_size') or 1}/DP{first.get('dp_size') or 1}/EP{first.get('ep_size') or 1}/PP{first.get('pp_size') or 1}"
    if first.get("speculative_algorithm"):
        block_size = first.get("speculative_block_size")
        spec_label = (
            f"{first['speculative_algorithm']}(b={block_size})"
            if block_size is not None
            else str(first["speculative_algorithm"])
        )
        topology += f" + {spec_label}"
    server_code = str(first.get("server_code") or "unknown")
    return {
        "arm_code": str(arm["arm_code"]),
        "round_uids": [str(item["round_uid"]) for item in rounds],
        "engine": engine,
        "topology": topology,
        "server_code": server_code,
    }


def build_revision_publication(
    warehouse: SqliteEvidenceWarehouse,
    revision_id: str,
    *,
    producer_instance_id: str,
    resource_id: str,
    stage: str,
    week_code: str,
    generated_at: str = "",
    supersedes_summary_sha256: str = "",
    min_sample_n: int = COMPARISON_MIN_SAMPLES,
) -> dict[str, Any]:
    revision = warehouse.get_revision(revision_id)
    if not revision:
        raise PublicationIncomplete(f"revision not found: {revision_id}")
    arms = list(revision["arms"])
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for item in arms:
        grouped[(str(item["arm_role"]), str(item["arm_code"]))].append(item)
    baseline_items = [items for (role, _code), items in grouped.items() if role == "baseline"]
    candidate_items = [items for (role, _code), items in grouped.items() if role == "recommended_candidate"]
    if not baseline_items or not candidate_items:
        raise PublicationIncomplete("revision requires baseline and recommended_candidate arms")
    baseline_arm = {"arm_code": baseline_items[0][0]["arm_code"], "rounds": baseline_items[0]}
    candidate_arm = {"arm_code": candidate_items[0][0]["arm_code"], "rounds": candidate_items[0]}
    baseline_spec = _arm_spec(baseline_arm, warehouse)
    candidate_spec = _arm_spec(candidate_arm, warehouse)

    baseline_perf: dict[tuple[str, str, int], dict[str, Any]] = {}
    candidate_perf: dict[tuple[str, str, int], dict[str, Any]] = {}
    for item in baseline_items[0]:
        for row in warehouse.list_perf_stages(str(item["round_uid"]), calculation_key=str(item["calculation_key"])):
            baseline_perf[(str(row["suite_name"]), str(row["stage_name"]), int(row["concurrency"]))] = row
    for item in candidate_items[0]:
        for row in warehouse.list_perf_stages(str(item["round_uid"]), calculation_key=str(item["calculation_key"])):
            candidate_perf[(str(row["suite_name"]), str(row["stage_name"]), int(row["concurrency"]))] = row

    if str(revision.get("gate_status") or "") == "PASS":
        for arm in [*baseline_items[0], *candidate_items[0]]:
            desc = warehouse.describe_round(str(arm["round_uid"])) or {}
            if str(desc.get("version_status") or "") != "verified" or any(
                str(desc.get(key) or "").strip().lower() in {"", "unknown", "missing"}
                for key in ("engine_version", "model_path", "python_version")
            ):
                raise PublicationIncomplete("DQ-1_VERSION: PASS publication requires verified stack versions")
        perf_rows = [*baseline_perf.values(), *candidate_perf.values()]
        if not perf_rows or any(str(row.get("tpot_reliability") or "") != "reliable" for row in perf_rows):
            raise PublicationIncomplete("DQ-3_TPOT_RELIABILITY: PASS publication requires reliable TPOT evidence")

    comparisons: list[dict[str, Any]] = []
    metrics = (
        ("output_tps", "wall_tps", "tok/s", "mean"),
        ("ttft_p95_ms", "ttft_p95_ms", "ms", "p95"),
        ("tpot_p95_ms", "tpot_p95_ms", "ms", "p95"),
    )
    min_n = max(COMPARISON_MIN_SAMPLES, int(min_sample_n))
    for scenario in sorted(set(baseline_perf) & set(candidate_perf)):
        base_row = baseline_perf[scenario]
        cand_row = candidate_perf[scenario]
        base_n = int(base_row.get("ok_count") or 0)
        cand_n = int(cand_row.get("ok_count") or 0)
        if base_n <= 0 or cand_n <= 0:
            continue
        sample_sufficient = base_n >= min_n and cand_n >= min_n
        for metric_code, column, unit, aggregation in metrics:
            if len(comparisons) >= 12:
                break
            base_value = base_row.get(column)
            cand_value = cand_row.get(column)
            if base_value is None or cand_value is None:
                continue
            reliability = "reliable"
            if metric_code.startswith("tpot"):
                values = {str(base_row.get("tpot_reliability")), str(cand_row.get("tpot_reliability"))}
                reliability = (
                    "reliable"
                    if values == {"reliable"}
                    else ("buffered_distorted" if "buffered_distorted" in values else "insufficient")
                )
            if not sample_sufficient and reliability == "reliable":
                reliability = "insufficient"
            base_num, cand_num = float(base_value), float(cand_value)
            delta = round(cand_num - base_num, 6)
            delta_pct = None if reliability != "reliable" or base_num == 0 else round(delta / base_num * 100.0, 4)
            refs = sorted(
                {_ref(str(base_row["source_artifact_sha256"])), _ref(str(cand_row["source_artifact_sha256"]))}
            )
            comparisons.append(
                {
                    "metric_code": metric_code,
                    "scenario_key": f"{scenario[0]}:c{scenario[2]}:{scenario[1]}",
                    "unit": unit,
                    "aggregation": aggregation,
                    "baseline": base_num,
                    "candidate": cand_num,
                    "delta": delta,
                    "delta_pct": delta_pct,
                    "baseline_n": base_n,
                    "candidate_n": cand_n,
                    "reliability": reliability,
                    "evidence_refs": refs,
                }
            )
    if not comparisons:
        raise PublicationIncomplete("revision has no comparable reliable metric pairs")
    if str(revision.get("gate_status") or "") == "PASS" and any(
        item["reliability"] != "reliable" for item in comparisons
    ):
        raise PublicationIncomplete(
            "DQ_SAMPLE_SIZE_BELOW_MINIMUM: PASS publication requires reliable comparisons with sufficient samples"
        )

    quality_results: list[dict[str, Any]] = []
    evidence_shas: set[str] = set()
    for item in candidate_items[0]:
        for row in warehouse.list_intel_results(str(item["round_uid"]), calculation_key=str(item["calculation_key"])):
            digest = str(row["source_artifact_sha256"])
            evidence_shas.add(digest)
            verdict = "WARN" if str(row["verdict"]) == "CONDITIONAL" else str(row["verdict"])
            quality_results.append(
                {
                    "suite_code": str(row["suite_name"]),
                    "scorer_version": str(row["scorer_version"]),
                    "total_count": int(row["total_count"]),
                    "http_ok_count": int(row["http_ok_count"]),
                    "passed_count": int(row["passed_count"]),
                    "pass_rate": row.get("pass_rate"),
                    "verdict": verdict,
                    "threshold_policy_version": str(row["threshold_policy_version"]),
                    "evidence_ref": _ref(digest),
                }
            )
    for item in comparisons:
        for value in item["evidence_refs"]:
            evidence_shas.add(value.removeprefix("sha256:"))
    findings_raw = json.loads(revision.get("technical_findings_json") or "[]")
    findings = []
    risks = []
    for finding in findings_raw if isinstance(findings_raw, list) else []:
        if not isinstance(finding, dict):
            continue
        severity = str(finding.get("severity") or "P2")
        findings.append(
            {
                "code": str(finding.get("code") or "UNCLASSIFIED"),
                "severity": severity,
                "blocking": bool(finding.get("blocking")),
            }
        )
        if findings[-1]["blocking"] or severity in {"P0", "P1"}:
            ref = next(iter(sorted(evidence_shas)), "0" * 64)
            risks.append(
                {
                    "severity": severity,
                    "code": findings[-1]["code"],
                    "summary": str(finding.get("summary") or findings[-1]["code"]),
                    "blocking": findings[-1]["blocking"],
                    "evidence_ref": _ref(ref),
                }
            )
    report_sha = str(revision.get("report_artifact_sha256") or "")
    if not _HEX_RE.fullmatch(report_sha):
        report_sha = ""
    supersedes_sha = str(supersedes_summary_sha256 or "").strip().lower()
    if int(revision["revision_no"]) > 1 and not supersedes_sha and revision.get("supersedes_revision_id"):
        previous = build_revision_publication(
            warehouse,
            str(revision["supersedes_revision_id"]),
            producer_instance_id=producer_instance_id,
            resource_id=resource_id,
            stage=stage,
            week_code=week_code,
            min_sample_n=min_sample_n,
        )
        supersedes_sha = str(previous["document_sha256"])
    generated = generated_at or str(revision.get("sealed_at") or _now())
    document: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "producer": {
            "instance_id": str(producer_instance_id),
            "warehouse_schema_version": "002_benchmark_warehouse",
            "generated_at": generated,
        },
        "publication_id": f"{producer_instance_id}:{revision['campaign_id']}:rev{revision['revision_no']}",
        "campaign_id": str(revision["campaign_id"]),
        "summary_revision": int(revision["revision_no"]),
        "supersedes_summary_sha256": supersedes_sha,
        "dedupe_key": f"inferbench:{producer_instance_id}:{revision['campaign_id']}",
        "week_code": str(week_code),
        "resource_id": str(resource_id),
        "stage": str(stage),
        "baseline_spec_summary": baseline_spec,
        "candidate_spec_summary": candidate_spec,
        "comparisons": comparisons,
        "quality_results": quality_results,
        "technical_gate": {
            "status": str(revision["gate_status"]),
            "policy_version": str(revision["gate_policy_version"]),
            "findings": findings,
        },
        "risk_flags": risks,
        "references": {
            "report_artifact_sha256": report_sha,
            "evidence_refs": [_ref(item) for item in sorted(evidence_shas)],
        },
    }
    document["document_sha256"] = publication_document_sha256(document)
    errors = validate_publication_document(document)
    if errors:
        raise PublicationValidationError(errors)
    return document


class PublicationBridge:
    """Export one sealed revision as canonical JSON or POST it to the weekly ledger."""

    def __init__(self, *, portal_url: str = "", portal_token: str = "", timeout_sec: float = 15.0) -> None:
        self.portal_url = str(portal_url or "").strip()
        self.portal_token = str(portal_token or "").strip()
        self.timeout_sec = max(0.1, float(timeout_sec))

    def export_document(self, document: Mapping[str, Any], *, out: Path, dry_run: bool = False) -> dict[str, Any]:
        checked = dict(document)
        errors = validate_publication_document(checked)
        if errors:
            raise PublicationValidationError(errors)
        payload = canonical_json_bytes(checked)
        target = Path(out).expanduser().resolve()
        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(prefix=".publication-v2-", suffix=".json", dir=str(target.parent))
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload + b"\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp_name, target)
            except Exception:
                Path(temp_name).unlink(missing_ok=True)
                raise
        return {
            "ok": True,
            "contract_version": CONTRACT_VERSION,
            "mode": "contract_file",
            "dry_run": dry_run,
            "written": not dry_run,
            "path": str(target),
            "document_sha256": checked["document_sha256"],
            "payload_size": len(payload),
            "summary_revision": checked["summary_revision"],
        }

    def post(self, document: Mapping[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
        errors = validate_publication_document(document)
        if errors:
            raise PublicationValidationError(errors)
        if not self.portal_url:
            raise ValueError("portal_url is required for online publication")
        endpoint = self.portal_url.rstrip("/")
        if not endpoint.endswith(PORTAL_PATH):
            endpoint += PORTAL_PATH
        body = {"document": dict(document), "dry_run": bool(dry_run)}
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.portal_token:
            headers["Authorization"] = f"Bearer {self.portal_token}"
        request = Request(endpoint, data=canonical_json_bytes(body), headers=headers, method="POST")
        status = 0
        response_body: Any = {}
        transport_error = ""
        try:
            with urlopen(request, timeout=self.timeout_sec) as response:  # noqa: S310 - configured portal
                status = int(getattr(response, "status", 200))
                raw = response.read()
        except HTTPError as exc:
            status = int(exc.code)
            raw = exc.read()
        except URLError as exc:
            transport_error = str(exc.reason)
            raw = b""
        if raw:
            try:
                response_body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                response_body = {"detail": raw.decode("utf-8", errors="replace")}
        ok = status in {200, 201} and isinstance(response_body, dict) and response_body.get("ok") is not False
        report: dict[str, Any] = {
            "ok": ok,
            "contract_version": CONTRACT_VERSION,
            "mode": "portal_http",
            "dry_run": bool(dry_run),
            "http_status": status,
            "document_sha256": document.get("document_sha256"),
            "summary_revision": document.get("summary_revision"),
        }
        if transport_error:
            report["error_type"] = "transport_error"
            report["error"] = transport_error
        elif not ok:
            code = response_body.get("error_code") if isinstance(response_body, dict) else ""
            report["error_type"] = code or "http_error"
            report["error"] = response_body
        if response_body:
            report["portal_response"] = response_body
        return report

    def sync(
        self,
        warehouse: SqliteEvidenceWarehouse,
        revision_id: str,
        *,
        producer_instance_id: str,
        resource_id: str,
        stage: str,
        week_code: str,
        supersedes_summary_sha256: str = "",
        out: Path | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        document = build_revision_publication(
            warehouse,
            revision_id,
            producer_instance_id=producer_instance_id,
            resource_id=resource_id,
            stage=stage,
            week_code=week_code,
            supersedes_summary_sha256=supersedes_summary_sha256,
        )
        if self.portal_url:
            return self.post(document, dry_run=dry_run)
        if out is None:
            raise ValueError("--out is required for offline publication export")
        return self.export_document(document, out=out, dry_run=dry_run)
