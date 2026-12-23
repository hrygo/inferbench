"""Transactional validation and sealing for immutable evidence revisions."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

_TRIGGER_CODES = (
    "REVISION_SEGMENT_SCOPE_MISMATCH",
    "REVISION_FULL_SEGMENT_CONFLICT",
    "REVISION_MULTIPLE_PRIMARY_ARMS",
    "REVISION_SEGMENT_CONFIG_OR_STACK_DRIFT",
)
_CONFIG_FIELDS = (
    "served_model_name",
    "tp_size",
    "dp_size",
    "ep_size",
    "pp_size",
    "context_length",
    "kv_cache_dtype",
    "chunked_prefill_size",
    "max_running_requests",
    "mem_fraction_static",
    "cuda_graph_max_bs",
    "chat_template",
    "reasoning_parser",
    "tool_call_parser",
    "speculative_algorithm",
    "speculative_num_draft_tokens",
    "speculative_block_size",
    "moe_a2a_backend",
    "argv_sanitized_json",
    "env_sanitized_json",
)
_STACK_FIELDS = (
    "engine_name",
    "engine_version",
    "image_ref",
    "image_digest",
    "python_version",
    "torch_version",
    "runtime_sdk",
    "runtime_sdk_version",
    "model_name",
    "model_path",
    "model_quant",
    "extra_versions_json",
)


class RevisionConstraintError(RuntimeError):
    """Stable revision validation error mapped by the repository adapter."""

    def __init__(self, message: str, *, code: str) -> None:
        self.code = code
        super().__init__(message)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _json_text(value: Any, *, default: Any) -> str:
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            parsed = default
        return (
            value
            if isinstance(parsed, (dict, list))
            else json.dumps(default, ensure_ascii=False, separators=(",", ":"))
        )
    return json.dumps(default if value is None else value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _json_value(value: Any, *, default: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default
    return default if value is None else value


def validate_revision_arms(conn: sqlite3.Connection, arms: list[Mapping[str, Any]]) -> None:
    grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    round_rows: dict[str, sqlite3.Row] = {}
    for arm in arms:
        uid = str(arm.get("round_uid") or "")
        row = conn.execute("SELECT * FROM bench_rounds WHERE round_uid=?", (uid,)).fetchone()
        if not row:
            raise RevisionConstraintError(f"unknown round: {uid}", code="REVISION_ROUND_MISSING")
        if row["round_scope"] == "partial":
            raise RevisionConstraintError("partial round cannot enter a sealed revision", code="REVISION_PARTIAL_ROUND")
        segment = str(arm.get("segment_role") or "full")
        if row["round_scope"] != segment:
            raise RevisionConstraintError(
                "segment_role does not match round_scope",
                code="REVISION_SEGMENT_SCOPE_MISMATCH",
            )
        round_rows[uid] = row
        grouped.setdefault((str(arm["arm_role"]), str(arm["arm_code"])), []).append(arm)
    for items in grouped.values():
        full = [item for item in items if str(item.get("segment_role") or "full") == "full"]
        segments = [item for item in items if str(item.get("segment_role") or "full") != "full"]
        if full and segments:
            raise RevisionConstraintError("full and segment rounds cannot mix", code="REVISION_FULL_SEGMENT_CONFLICT")
        if len(full) > 1:
            raise RevisionConstraintError("one arm can bind only one full round", code="REVISION_MULTIPLE_FULL_ROUNDS")
        if not segments:
            continue
        roles = {str(item.get("segment_role")) for item in segments}
        if roles != {"perf_only", "ext_intel_only"} or len(segments) != 2:
            raise RevisionConstraintError(
                "complementary segments must be perf_only + ext_intel_only",
                code="REVISION_SEGMENT_INCOMPLETE",
            )
        identities = {
            (
                round_rows[str(item["round_uid"])]["config_sha256"],
                round_rows[str(item["round_uid"])]["stack_sha256"],
            )
            for item in segments
        }
        if len(identities) != 1:
            raise RevisionConstraintError(
                "segment config or stack drifted",
                code="REVISION_SEGMENT_CONFIG_OR_STACK_DRIFT",
            )
        perf_round = next(str(item["round_uid"]) for item in segments if item["segment_role"] == "perf_only")
        intel_round = next(str(item["round_uid"]) for item in segments if item["segment_role"] == "ext_intel_only")

        def _round_suites(round_id: str) -> set[str]:
            perf_names = {
                str(row["suite_name"])
                for row in conn.execute(
                    "SELECT DISTINCT suite_name FROM bench_perf_stages WHERE round_uid=?", (round_id,)
                )
            }
            intel_names = {
                str(row["suite_name"])
                for row in conn.execute(
                    "SELECT DISTINCT suite_name FROM bench_intel_results WHERE round_uid=?", (round_id,)
                )
            }
            return perf_names | intel_names

        if _round_suites(perf_round) & _round_suites(intel_round):
            raise RevisionConstraintError(
                "complementary segment suites overlap",
                code="REVISION_SEGMENT_SUITE_OVERLAP",
            )


def _validate_pass_gates(conn: sqlite3.Connection, arms: list[Mapping[str, Any]], gate_status: str) -> None:
    if gate_status != "PASS":
        return
    for arm in arms:
        uid = str(arm.get("round_uid") or "")
        stack = conn.execute(
            """
            SELECT r.round_scope, s.version_status, s.engine_version,
                   s.model_path, s.python_version
              FROM bench_rounds r
              JOIN sw_stack_versions s ON s.stack_sha256 = r.stack_sha256
             WHERE r.round_uid=?
            """,
            (uid,),
        ).fetchone()
        core_complete = bool(stack) and all(
            str(stack[key] or "").strip().lower() not in {"", "unknown", "missing"}
            for key in ("engine_version", "model_path", "python_version")
        )
        if not core_complete or str(stack["version_status"]) != "verified":
            raise RevisionConstraintError(
                f"PASS revision requires verified stack versions: {uid}",
                code="DQ-1_VERSION",
            )
        reliability = {
            str(row["tpot_reliability"])
            for row in conn.execute(
                """
                SELECT DISTINCT tpot_reliability
                  FROM bench_perf_stages
                 WHERE round_uid=? AND calculation_key=?
                """,
                (uid, str(arm.get("calculation_key") or "")),
            )
        }
        if str(stack["round_scope"]) in {"full", "perf_only"}:
            if reliability != {"reliable"}:
                raise RevisionConstraintError(
                    f"PASS revision requires reliable TPOT evidence: {uid}",
                    code="DQ-3_TPOT_RELIABILITY",
                )
        elif reliability and reliability != {"reliable"}:
            raise RevisionConstraintError(
                f"PASS revision requires reliable TPOT evidence: {uid}",
                code="DQ-3_TPOT_RELIABILITY",
            )


def _declared_variation_names(round_rows: list[sqlite3.Row]) -> set[str]:
    names: set[str] = set()
    for row in round_rows:
        values = _json_value(row["declared_variations_json"], default=[])
        if not isinstance(values, list):
            continue
        for item in values:
            if isinstance(item, str) and item.strip():
                names.add(item.strip())
            elif isinstance(item, Mapping):
                for key in ("path", "field", "parameter", "name"):
                    value = str(item.get(key) or "").strip()
                    if value:
                        names.add(value)
    return names


def _spec_decode_drift_findings(
    conn: sqlite3.Connection,
    round_rows: list[sqlite3.Row],
) -> list[dict[str, Any]]:
    """Flag counters that contradict the declared speculative-decoding config."""
    findings: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    configs: dict[str, sqlite3.Row | None] = {}
    for row in round_rows:
        counters = _json_value(row["spec_decode_counters_json"], default={})
        if not isinstance(counters, Mapping) or "num_drafts_total" not in counters:
            continue
        raw_total = counters.get("num_drafts_total")
        if isinstance(raw_total, bool):
            continue
        try:
            total = int(raw_total)
        except (TypeError, ValueError):
            continue
        if total < 0:
            continue
        config_id = str(row["config_sha256"])
        if config_id not in configs:
            configs[config_id] = conn.execute(
                "SELECT * FROM instance_config_snapshots WHERE config_sha256=?",
                (config_id,),
            ).fetchone()
        config = configs[config_id]
        if config is None:
            continue
        algorithm = str(config["speculative_algorithm"] or "").strip()
        try:
            draft_tokens = int(config["speculative_num_draft_tokens"] or 0)
        except (TypeError, ValueError):
            draft_tokens = 0
        configured = bool(algorithm) and draft_tokens > 0
        if configured == (total > 0):
            continue
        round_key = str(row["round_uid"])
        finding = {
            "code": "UNINTENDED_DRIFT",
            "severity": "P2",
            "blocking": False,
            "summary": (f"unintended_drift: spec_decode.num_drafts_total (round {round_key})"),
        }
        key = (finding["code"], finding["summary"])
        if key not in seen:
            seen.add(key)
            findings.append(finding)
    return findings


def _dq2_findings(conn: sqlite3.Connection, arms: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    baseline_arms = [item for item in arms if str(item.get("arm_role")) == "baseline"]
    candidate_arms = [item for item in arms if str(item.get("arm_role")) == "recommended_candidate"]
    baseline_rows = [
        conn.execute("SELECT * FROM bench_rounds WHERE round_uid=?", (str(item["round_uid"]),)).fetchone()
        for item in baseline_arms
    ]
    candidate_rows = [
        conn.execute("SELECT * FROM bench_rounds WHERE round_uid=?", (str(item["round_uid"]),)).fetchone()
        for item in candidate_arms
    ]
    baseline_rows = [row for row in baseline_rows if row is not None]
    candidate_rows = [row for row in candidate_rows if row is not None]
    findings = _spec_decode_drift_findings(conn, [*baseline_rows, *candidate_rows])
    if len({str(item.get("arm_code")) for item in baseline_arms}) != 1:
        return findings
    if len({str(item.get("arm_code")) for item in candidate_arms}) != 1:
        return findings
    if not baseline_rows or not candidate_rows:
        return findings
    declared = _declared_variation_names([*baseline_rows, *candidate_rows])
    declared_leaves = {name.rsplit(".", 1)[-1] for name in declared}
    config_ids = {str(row["config_sha256"]) for row in [*baseline_rows, *candidate_rows]}
    stack_ids = {str(row["stack_sha256"]) for row in [*baseline_rows, *candidate_rows]}
    configs = {
        str(uid): conn.execute("SELECT * FROM instance_config_snapshots WHERE config_sha256=?", (uid,)).fetchone()
        for uid in config_ids
    }
    stacks = {
        str(uid): conn.execute("SELECT * FROM sw_stack_versions WHERE stack_sha256=?", (uid,)).fetchone()
        for uid in stack_ids
    }
    base_config = configs[str(baseline_rows[0]["config_sha256"])]
    cand_config = configs[str(candidate_rows[0]["config_sha256"])]
    base_stack = stacks[str(baseline_rows[0]["stack_sha256"])]
    cand_stack = stacks[str(candidate_rows[0]["stack_sha256"])]
    for prefix, base, cand, fields in (
        ("config", base_config, cand_config, _CONFIG_FIELDS),
        ("stack", base_stack, cand_stack, _STACK_FIELDS),
    ):
        for field in fields:
            if base[field] == cand[field]:
                continue
            code = "DECLARED_VARIATION" if field in declared or field in declared_leaves else "UNINTENDED_DRIFT"
            findings.append(
                {
                    "code": code,
                    "severity": "P2",
                    "blocking": False,
                    "summary": f"{code.lower()}: {prefix}.{field}",
                }
            )
    return findings


def seal_revision_row(
    conn: sqlite3.Connection,
    record: Mapping[str, Any],
    arms: list[Mapping[str, Any]],
) -> dict[str, Any]:
    campaign_id = str(record.get("campaign_id") or "").strip()
    if not campaign_id:
        raise ValueError("campaign_id is required")
    gate_status = str(record.get("gate_status") or "INCONCLUSIVE")
    validate_revision_arms(conn, arms)
    _validate_pass_gates(conn, arms, gate_status)
    latest = conn.execute(
        "SELECT revision_id, revision_no FROM bench_evidence_revisions WHERE campaign_id=? ORDER BY revision_no DESC LIMIT 1",
        (campaign_id,),
    ).fetchone()
    revision_no = int(record.get("revision_no") or ((latest["revision_no"] if latest else 0) + 1))
    if latest and revision_no != int(latest["revision_no"]) + 1:
        raise RevisionConstraintError("revision_no must increment by one", code="REVISION_SEQUENCE_CONFLICT")
    revision_id = str(record.get("revision_id") or f"{campaign_id}:rev{revision_no}")
    supersedes = str(record.get("supersedes_revision_id") or (latest["revision_id"] if latest else ""))
    findings = _json_value(record.get("technical_findings_json"), default=[])
    findings = findings if isinstance(findings, list) else []
    existing = {
        (str(item.get("code") or ""), str(item.get("summary") or "")) for item in findings if isinstance(item, Mapping)
    }
    for finding in _dq2_findings(conn, arms):
        key = (finding["code"], finding["summary"])
        if key not in existing:
            findings.append(finding)
            existing.add(key)
    raw_basis = _json_value(record.get("comparison_basis_json"), default={})
    comparison_basis = dict(raw_basis) if isinstance(raw_basis, Mapping) else {}
    if not comparison_basis:
        raise RevisionConstraintError(
            "comparison_basis_json is required",
            code="REVISION_COMPARISON_BASIS_INVALID",
        )
    if (
        not isinstance(comparison_basis.get("metric_definitions_version"), str)
        or not str(comparison_basis.get("metric_definitions_version")).strip()
    ):
        raise RevisionConstraintError(
            "metric_definitions_version is required",
            code="REVISION_COMPARISON_BASIS_INVALID",
        )
    workload_signature = comparison_basis.get("workload_signature")
    workload_signatures = comparison_basis.get("workload_signatures")
    has_signature = isinstance(workload_signature, str) and bool(workload_signature.strip())
    has_signatures = (
        isinstance(workload_signatures, list)
        and bool(workload_signatures)
        and all(isinstance(item, str) and item.strip() for item in workload_signatures)
    )
    if not has_signature and not has_signatures:
        raise RevisionConstraintError(
            "workload_signature or workload_signatures is required",
            code="REVISION_COMPARISON_BASIS_INVALID",
        )
    round_uids = [str(arm["round_uid"]) for arm in arms]
    round_rows_for_basis = [
        conn.execute("SELECT * FROM bench_rounds WHERE round_uid=?", (uid,)).fetchone() for uid in round_uids
    ]
    declared_list = sorted(_declared_variation_names([r for r in round_rows_for_basis if r is not None]))
    comparison_basis["baseline_round_uids"] = [
        str(arm["round_uid"]) for arm in arms if str(arm.get("arm_role")) == "baseline"
    ]
    comparison_basis["candidate_round_uids"] = [
        str(arm["round_uid"]) for arm in arms if str(arm.get("arm_role")) == "recommended_candidate"
    ]
    comparison_basis["calculation_keys"] = {str(arm["round_uid"]): str(arm["calculation_key"]) for arm in arms}
    comparison_basis["declared_variations"] = declared_list
    conn.execute(
        """
        INSERT INTO bench_evidence_revisions(
            revision_id, campaign_id, revision_no, supersedes_revision_id, gate_status,
            gate_policy_version, comparison_basis_json, technical_findings_json,
            report_artifact_sha256, sealed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            revision_id,
            campaign_id,
            revision_no,
            supersedes or None,
            gate_status,
            str(record.get("gate_policy_version") or ""),
            _json_text(comparison_basis, default={}),
            _json_text(findings, default=[]),
            record.get("report_artifact_sha256"),
            str(record.get("sealed_at") or _now()),
        ),
    )
    for arm in arms:
        try:
            conn.execute(
                """
                INSERT INTO bench_revision_arms(
                    revision_id, arm_role, arm_code, segment_role, round_uid, calculation_key
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    revision_id,
                    str(arm["arm_role"]),
                    str(arm["arm_code"]),
                    str(arm.get("segment_role") or "full"),
                    str(arm["round_uid"]),
                    str(arm["calculation_key"]),
                ),
            )
        except sqlite3.IntegrityError as exc:
            text = str(exc)
            code = next((marker for marker in _TRIGGER_CODES if marker in text), "REVISION_CONSTRAINT_FAILED")
            raise RevisionConstraintError(text, code=code) from exc
    row = conn.execute("SELECT * FROM bench_evidence_revisions WHERE revision_id=?", (revision_id,)).fetchone()
    return dict(row)


def enrich_round_metadata_row(
    conn: sqlite3.Connection,
    existing: sqlite3.Row,
    *,
    observation_sha: str | None,
    stack_sha: str,
    config_sha: str,
    spec_counters: str,
) -> dict[str, Any]:
    """Monotonically update normalized metadata FKs and spec counters on an existing round."""
    next_obs = observation_sha if observation_sha else existing["server_observation_sha256"]
    next_spec = spec_counters if spec_counters != "{}" else existing["spec_decode_counters_json"]
    conn.execute(
        """
        UPDATE bench_rounds
        SET server_observation_sha256=?, stack_sha256=?, config_sha256=?, spec_decode_counters_json=?
        WHERE round_uid=?
        """,
        (next_obs, stack_sha, config_sha, next_spec, existing["round_uid"]),
    )
    updated = conn.execute("SELECT * FROM bench_rounds WHERE round_uid=?", (existing["round_uid"],)).fetchone()
    return {**dict(updated), "disposition": "METADATA_ENRICHED"}


# --- Multi-arm Study sealed revision ---------------------------------------

import hashlib as _hashlib_rev  # noqa: E402
from dataclasses import dataclass as _dc_rev  # noqa: E402
from datetime import datetime as _dt_rev  # noqa: E402

from inferbench.domain.policies import FORBIDDEN_TRACE_BODY_KEYS as _FORBIDDEN_TRACE_BODY_KEYS  # noqa: E402

_FORBIDDEN_STUDY_KEYS = frozenset(
    {
        "prompt",
        "response",
        "body",
        "messages",
        "authorization",
        "token",
        "gate_token",
        "api_key",
        "secret",
        "password",
        "cookie",
        "headers",
        "raw_prompt",
        "prompt_text",
        "input_text",
        "response_text",
        "gate_token_hash",
        "token_hash",
        "client_secret",
        "x-api-key",
        "access_token",
        "refresh_token",
    }
) | _FORBIDDEN_TRACE_BODY_KEYS


def _sanitize_study_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            lk = str(key).lower()
            if lk in _FORBIDDEN_STUDY_KEYS or lk in {"x-api-key", "access_token", "refresh_token"}:
                continue
            out[str(key)] = _sanitize_study_value(item)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_study_value(v) for v in value]
    if isinstance(value, str):
        from inferbench.domain.policies import redact_text

        return redact_text(value)
    return value


@_dc_rev(frozen=True)
class SealedRevision:
    revision_id: str
    study_id: str
    sealed_summary_sha256: str
    supersedes_summary_sha256: str
    payload: dict[str, Any]
    payload_bytes: int
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision_id": self.revision_id,
            "study_id": self.study_id,
            "sealed_summary_sha256": self.sealed_summary_sha256,
            "supersedes_summary_sha256": self.supersedes_summary_sha256,
            "payload_bytes": self.payload_bytes,
            "created_at": self.created_at,
        }


def _as_rev_dict(value: Any) -> Any:
    if hasattr(value, "to_dict"):
        return _as_rev_dict(value.to_dict())
    if isinstance(value, Mapping):
        return {k: _as_rev_dict(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_as_rev_dict(v) for v in value]
    if _dc_rev is not None and is_dataclass_rev(value) and not isinstance(value, type):
        return {f.name: _as_rev_dict(getattr(value, f.name)) for f in fields_rev(value)}
    return value


from dataclasses import fields as fields_rev  # noqa: E402
from dataclasses import is_dataclass as is_dataclass_rev  # noqa: E402


def _rev_json_default(value: Any) -> Any:
    raise TypeError(f"unsupported study revision value type: {type(value).__name__}")


def seal_study_revision(
    bundle: Any, scorecard: Any, supersedes_summary_sha256: str | None = None, *, sealed_at: str | None = None
) -> SealedRevision:
    """Build a deterministic, redacted, content-addressed immutable Study revision."""
    if isinstance(bundle, Mapping):
        b = bundle
        study = b.get("study")
    else:
        study = getattr(bundle, "study", None)
        b = bundle.to_dict() if hasattr(bundle, "to_dict") else {}
    study_dict = _as_rev_dict(study) or (b.get("study") if isinstance(b, Mapping) else {})
    if not isinstance(study_dict, Mapping):
        raise ValueError("seal_study_revision requires a StudyBundle")
    supersedes = str(supersedes_summary_sha256 or "").strip().lower()
    if supersedes and (len(supersedes) != 64 or any(c not in "0123456789abcdef" for c in supersedes)):
        raise ValueError("supersedes_summary_sha256 must be a lowercase sha256 hex digest")
    study_clean = _sanitize_study_value(dict(study_dict))
    study_clean.pop("gate_token_hash", None)
    payload: dict[str, Any] = {
        "schema": "inferbench.study.sealed.v1",
        "study": study_clean,
        "scorecard": _sanitize_study_value(_as_rev_dict(scorecard)),
        "supersedes_summary_sha256": supersedes or None,
    }
    for key in ("tracks", "waves", "arms", "arm_runs", "waivers"):
        if isinstance(b, Mapping) and key in b:
            payload[key] = _sanitize_study_value(_as_rev_dict(b.get(key)))
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=_rev_json_default).encode(
        "utf-8"
    )
    digest = _hashlib_rev.sha256(canonical).hexdigest()
    created = sealed_at or _dt_rev.now(timezone.utc).isoformat(timespec="seconds")
    return SealedRevision(
        revision_id=f"SREV-{digest[:16].upper()}",
        study_id=str(study_clean.get("study_id") or ""),
        sealed_summary_sha256=digest,
        supersedes_summary_sha256=supersedes,
        payload=payload,
        payload_bytes=len(canonical),
        created_at=created,
    )
