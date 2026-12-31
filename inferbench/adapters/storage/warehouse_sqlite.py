"""SQLite WAL implementation of the evidence warehouse."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from inferbench.adapters.storage.warehouse_revision import (
    RevisionConstraintError,
    enrich_round_metadata_row,
    seal_revision_row,
)
from inferbench.domain.evidence import (
    calculation_key,
    canonical_json_bytes,
    config_sha256,
    domain_separated_sha256,
    observation_physical_equal,
    observation_sha256,
    round_uid,
    stack_sha256,
)

MIGRATION_VERSION = "002_benchmark_warehouse"
MIGRATION_PATH = Path(__file__).with_name("migrations") / "002_benchmark_warehouse.sql"


class WarehouseError(RuntimeError):
    """Base error with a stable machine-readable code."""

    code = "WAREHOUSE_ERROR"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        self.code = code or self.code
        super().__init__(message)


class RoundConflict(WarehouseError):
    code = "ROUND_CONFLICT"


class NonDeterministicAnalysis(WarehouseError):
    code = "NON_DETERMINISTIC_ANALYSIS"


class RevisionConflict(WarehouseError):
    code = "REVISION_CONFLICT"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _json_text(value: Any, *, default: Any) -> str:
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            parsed = value
        return value if isinstance(parsed, (dict, list)) else canonical_json_bytes(default).decode("utf-8")
    return canonical_json_bytes(default if value is None else value).decode("utf-8")


def _normalize_json(value: Any, default: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default
    return default if value is None else value


class SqliteEvidenceWarehouse:
    """Single-writer evidence repository with append-only facts and immutable revisions."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def migrate(self) -> None:
        sql = MIGRATION_PATH.read_text(encoding="utf-8")
        with self.connection() as conn:
            conn.executescript(sql)
            columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(bench_intel_results)")}
            if "intel_score" not in columns:
                conn.execute("ALTER TABLE bench_intel_results ADD COLUMN intel_score REAL CHECK (intel_score IS NULL OR intel_score BETWEEN 0 AND 100)")
            legacy = conn.execute("SELECT result_uid, pass_rate FROM bench_intel_results WHERE intel_score IS NULL AND pass_rate IS NOT NULL").fetchall()
            for result_uid, pass_rate in legacy:
                score = round(float(pass_rate) * 100.0, 2)
                conn.execute("UPDATE bench_intel_results SET intel_score=? WHERE result_uid=?", (score, str(result_uid)))
        with self.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (MIGRATION_VERSION, _now()),
            )

    def schema_version(self) -> str:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT version FROM schema_migrations ORDER BY applied_at DESC, version DESC LIMIT 1"
            ).fetchone()
        return str(row["version"]) if row else ""

    @staticmethod
    def _sqlite_error(exc: sqlite3.IntegrityError, fallback: str) -> WarehouseError:
        text = str(exc)
        for marker in (
            "REVISION_SEGMENT_SCOPE_MISMATCH",
            "REVISION_FULL_SEGMENT_CONFLICT",
            "REVISION_MULTIPLE_PRIMARY_ARMS",
            "REVISION_SEGMENT_CONFIG_OR_STACK_DRIFT",
        ):
            if marker in text:
                return RevisionConflict(marker, code=marker)
        return WarehouseError(text, code=fallback)

    def register_batch(self, record: Mapping[str, Any]) -> Mapping[str, Any]:
        manifest_sha = str(record.get("manifest_sha256") or "").lower()
        importer = str(record.get("importer_version") or "").strip()
        batch_id = str(record.get("batch_id") or "").strip()
        if not batch_id or not importer:
            raise ValueError("batch_id and importer_version are required")
        with self.transaction(immediate=True) as conn:
            if manifest_sha:
                existing = conn.execute(
                    "SELECT * FROM ingestion_batches WHERE manifest_sha256=? AND importer_version=? LIMIT 1",
                    (manifest_sha, importer),
                ).fetchone()
                if existing:
                    disposition = "NO_CHANGE" if existing["status"] == "COMMITTED" else "RESUME"
                    return {**dict(existing), "disposition": disposition}
            collision = conn.execute(
                "SELECT * FROM ingestion_batches WHERE batch_id=?",
                (batch_id,),
            ).fetchone()
            if collision:
                if collision["manifest_sha256"] == manifest_sha and collision["importer_version"] == importer:
                    disposition = "NO_CHANGE" if collision["status"] == "COMMITTED" else "RESUME"
                    return {**dict(collision), "disposition": disposition}
                raise RoundConflict("batch_id already exists with a different manifest/importer", code="BATCH_CONFLICT")
            conn.execute(
                """
                INSERT INTO ingestion_batches(
                    batch_id, source_archive_sha256, manifest_sha256, importer_version,
                    status, started_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    str(record.get("source_archive_sha256") or "").lower(),
                    manifest_sha,
                    importer,
                    str(record.get("status") or "RECEIVED"),
                    str(record.get("started_at") or _now()),
                    str(record.get("completed_at") or ""),
                ),
            )
            row = conn.execute("SELECT * FROM ingestion_batches WHERE batch_id=?", (batch_id,)).fetchone()
        return {**dict(row), "disposition": "CREATED"}

    def update_batch_status(self, batch_id: str, status: str, *, completed_at: str = "") -> None:
        allowed = {"RECEIVED", "PARSED", "COMMITTED", "QUARANTINED", "FAILED"}
        if status not in allowed:
            raise ValueError(f"invalid batch status: {status}")
        with self.transaction() as conn:
            conn.execute(
                "UPDATE ingestion_batches SET status=?, completed_at=? WHERE batch_id=?",
                (status, completed_at or _now(), batch_id),
            )

    @staticmethod
    def _insert_artifact(conn: sqlite3.Connection, record: Mapping[str, Any]) -> None:
        required = ("sha256", "storage_key", "media_type", "byte_size", "created_at")
        if not all(record.get(key) not in (None, "") for key in required):
            raise ValueError("evidence artifact is missing required fields")
        conn.execute(
            """
            INSERT OR IGNORE INTO evidence_artifacts(
                sha256, storage_scope, storage_key, media_type, byte_size,
                redaction_policy_version, created_at
            ) VALUES (?, 'vault', ?, ?, ?, ?, ?)
            """,
            (
                str(record["sha256"]).lower(),
                str(record["storage_key"]),
                str(record["media_type"]),
                int(record["byte_size"]),
                str(record.get("redaction_policy_version") or ""),
                str(record.get("created_at") or _now()),
            ),
        )

    def _ensure_campaign(self, conn: sqlite3.Connection, record: Mapping[str, Any]) -> str:
        campaign_id = str(record.get("campaign_id") or "").strip()
        if not campaign_id:
            raise ValueError("campaign_id is required")
        conn.execute(
            """
            INSERT OR IGNORE INTO bench_campaigns(
                campaign_id, week_code, resource_id, analysis_label, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                campaign_id,
                str(record.get("week_code") or ""),
                str(record.get("resource_id") or ""),
                str(record.get("analysis_label") or ""),
                str(record.get("campaign_created_at") or _now()),
            ),
        )
        return campaign_id

    def _insert_observation(self, conn: sqlite3.Connection, value: Mapping[str, Any]) -> str:
        data = dict(value)
        data["topology_json"] = _normalize_json(data.get("topology_json"), {})
        sha = str(data.get("observation_sha256") or observation_sha256(data)).lower()
        conn.execute(
            """
            INSERT OR IGNORE INTO hw_observations(
                observation_sha256, server_code, hardware_spec_id, catalog_version,
                observed_vendor, observed_model, card_count, vram_per_card_gb, total_vram_gb,
                cpu_model, cpu_cores, ram_gb, interconnect_type, os_release, kernel_version,
                driver_version, firmware_version, topology_json, source_artifact_sha256, captured_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sha,
                str(data.get("server_code") or ""),
                str(data.get("hardware_spec_id") or ""),
                str(data.get("catalog_version") or ""),
                str(data.get("observed_vendor") or ""),
                str(data.get("observed_model") or ""),
                int(data.get("card_count") or 0),
                data.get("vram_per_card_gb"),
                data.get("total_vram_gb"),
                str(data.get("cpu_model") or ""),
                data.get("cpu_cores"),
                data.get("ram_gb"),
                str(data.get("interconnect_type") or ""),
                str(data.get("os_release") or ""),
                str(data.get("kernel_version") or ""),
                str(data.get("driver_version") or ""),
                str(data.get("firmware_version") or ""),
                canonical_json_bytes(data["topology_json"]).decode("utf-8"),
                str(data.get("source_artifact_sha256") or "").lower(),
                str(data.get("captured_at") or _now()),
            ),
        )
        return sha

    def _insert_stack(self, conn: sqlite3.Connection, value: Mapping[str, Any]) -> str:
        data = dict(value)
        data["extra_versions_json"] = _normalize_json(data.get("extra_versions_json"), {})
        required_versions = ("engine_version", "model_path", "python_version")
        missing_version = any(
            str(data.get(key) or "").strip().lower() in {"", "unknown", "missing"}
            for key in required_versions
        )
        status = str(data.get("version_status") or "").strip().lower()
        if missing_version:
            data["version_status"] = "missing"
        elif status not in {"verified", "inferred"}:
            data["version_status"] = "inferred"
        else:
            data["version_status"] = status
        sha = str(data.get("stack_sha256") or stack_sha256(data)).lower()
        conn.execute(
            """
            INSERT OR IGNORE INTO sw_stack_versions(
                stack_sha256, engine_name, engine_version, version_status, image_ref,
                image_digest, python_version, torch_version, runtime_sdk,
                runtime_sdk_version, model_name, model_path, model_quant,
                extra_versions_json, source_artifact_sha256, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sha,
                str(data.get("engine_name") or "unknown"),
                str(data.get("engine_version") or "unknown"),
                str(data.get("version_status") or "missing"),
                str(data.get("image_ref") or ""),
                str(data.get("image_digest") or ""),
                str(data.get("python_version") or ""),
                str(data.get("torch_version") or ""),
                str(data.get("runtime_sdk") or ""),
                str(data.get("runtime_sdk_version") or ""),
                str(data.get("model_name") or ""),
                str(data.get("model_path") or ""),
                str(data.get("model_quant") or ""),
                canonical_json_bytes(data["extra_versions_json"]).decode("utf-8"),
                str(data.get("source_artifact_sha256") or "").lower(),
                str(data.get("created_at") or _now()),
            ),
        )
        return sha

    def _insert_config(self, conn: sqlite3.Connection, value: Mapping[str, Any]) -> str:
        data = dict(value)
        data["argv_sanitized_json"] = _normalize_json(data.get("argv_sanitized_json"), [])
        data["env_sanitized_json"] = _normalize_json(data.get("env_sanitized_json"), {})
        sha = str(data.get("config_sha256") or config_sha256(data)).lower()
        conn.execute(
            """
            INSERT OR IGNORE INTO instance_config_snapshots(
                config_sha256, config_hash_version, served_model_name, tp_size, dp_size,
                ep_size, pp_size, context_length, kv_cache_dtype, chunked_prefill_size,
                max_running_requests, mem_fraction_static, cuda_graph_max_bs, chat_template,
                reasoning_parser, tool_call_parser, speculative_algorithm,
                speculative_num_draft_tokens, speculative_block_size, moe_a2a_backend,
                argv_sanitized_json, env_sanitized_json, source_artifact_sha256, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sha,
                str(data.get("config_hash_version") or "config-v1"),
                str(data.get("served_model_name") or ""),
                int(data.get("tp_size") or 1),
                int(data.get("dp_size") or 1),
                int(data.get("ep_size") or 1),
                int(data.get("pp_size") or 1),
                int(data.get("context_length") or 0),
                str(data.get("kv_cache_dtype") or ""),
                data.get("chunked_prefill_size"),
                data.get("max_running_requests"),
                data.get("mem_fraction_static"),
                data.get("cuda_graph_max_bs"),
                data.get("chat_template"),
                data.get("reasoning_parser"),
                data.get("tool_call_parser"),
                data.get("speculative_algorithm"),
                data.get("speculative_num_draft_tokens"),
                data.get("speculative_block_size"),
                data.get("moe_a2a_backend"),
                canonical_json_bytes(data["argv_sanitized_json"]).decode("utf-8"),
                canonical_json_bytes(data["env_sanitized_json"]).decode("utf-8"),
                str(data.get("source_artifact_sha256") or "").lower(),
                str(data.get("created_at") or _now()),
            ),
        )
        return sha

    def ingest_round_in_conn(
        self, conn: sqlite3.Connection, record: Mapping[str, Any], artifacts: Iterable[Mapping[str, Any]],
        *, allow_artifact_upgrade: bool = False, allow_metadata_enrichment: bool = False,
    ) -> Mapping[str, Any]:
        artifact_rows = [dict(item) for item in artifacts]
        if not artifact_rows:
            raise ValueError("at least one sanitized artifact is required for a round")
        uid = str(record.get("round_uid") or round_uid(
            str(record.get("campaign_id") or ""),
            str(record.get("arm_code") or ""),
            str(record.get("round_code") or ""),
        ))
        source_sha = str(record.get("source_artifact_sha256") or artifact_rows[0]["sha256"]).lower()
        campaign_id = self._ensure_campaign(conn, record)
        for artifact in artifact_rows:
            self._insert_artifact(conn, artifact)
        observation_sha = (
            self._insert_observation(conn, record["hw_observation"])
            if record.get("hw_observation")
            else None
        )
        stack_sha = self._insert_stack(conn, dict(record.get("stack") or {}))
        config_sha = self._insert_config(conn, dict(record.get("config") or {}))
        spec_counters = _json_text(record.get("spec_decode_counters_json"), default={})
        declared_vars = _json_text(record.get("declared_variations_json"), default=[])
        spec_ranks = _json_text(record.get("spec_rank_metrics_json"), default=[])
        values = (
            uid, campaign_id, str(record.get("arm_code") or ""), str(record.get("round_code") or ""),
            str(record.get("round_scope") or "partial"), observation_sha, stack_sha, config_sha,
            source_sha, str(record.get("source_member_path") or ""), str(record.get("batch_id") or ""),
            str(record.get("importer_version") or ""), spec_counters, declared_vars, spec_ranks,
            record.get("started_at"), record.get("ended_at"), str(record.get("ingested_at") or _now()),
        )
        existing = conn.execute("SELECT * FROM bench_rounds WHERE round_uid=?", (uid,)).fetchone()
        if existing:
            obs_same = existing["server_observation_sha256"] == observation_sha
            if not obs_same and allow_artifact_upgrade and existing["server_observation_sha256"] and observation_sha:
                old_obs = conn.execute("SELECT * FROM hw_observations WHERE observation_sha256=?", (existing["server_observation_sha256"],)).fetchone()
                new_obs = conn.execute("SELECT * FROM hw_observations WHERE observation_sha256=?", (observation_sha,)).fetchone()
                obs_same = bool(old_obs and new_obs and observation_physical_equal(dict(old_obs), dict(new_obs)))
            physical_same = (
                existing["campaign_id"] == campaign_id
                and existing["arm_code"] == values[2]
                and existing["round_code"] == values[3]
                and existing["round_scope"] == values[4]
                and obs_same
                and existing["stack_sha256"] == stack_sha
                and existing["config_sha256"] == config_sha
                and existing["source_member_path"] == values[9]
                and existing["spec_decode_counters_json"] == spec_counters
                and existing["declared_variations_json"] == declared_vars
                and existing["spec_rank_metrics_json"] == spec_ranks
            )
            if physical_same and existing["source_artifact_sha256"] == source_sha and existing["server_observation_sha256"] == observation_sha:
                outcome = {**dict(existing), "disposition": "NO_CHANGE"}
            elif allow_artifact_upgrade and physical_same and existing["importer_version"] != values[11]:
                outcome = {**dict(existing), "disposition": "ARTIFACT_UPGRADED"}
            elif (
                allow_metadata_enrichment
                and existing["importer_version"] != values[11]
                and (existing["campaign_id"], existing["arm_code"], existing["round_code"], existing["round_scope"]) == (campaign_id, values[2], values[3], values[4])
            ):
                outcome = enrich_round_metadata_row(conn, existing, observation_sha=observation_sha, stack_sha=stack_sha, config_sha=config_sha, spec_counters=spec_counters)
            else:
                raise RoundConflict(f"ROUND_CONFLICT for {uid}")
        else:
            try:
                conn.execute(
                    """
                    INSERT INTO bench_rounds(
                        round_uid, campaign_id, arm_code, round_code, round_scope,
                        server_observation_sha256, stack_sha256, config_sha256,
                        source_artifact_sha256, source_member_path, batch_id, importer_version,
                        spec_decode_counters_json, declared_variations_json, spec_rank_metrics_json,
                        started_at, ended_at, ingested_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    values,
                )
            except sqlite3.IntegrityError as exc:
                raise self._sqlite_error(exc, "ROUND_CONFLICT") from exc
            row = conn.execute("SELECT * FROM bench_rounds WHERE round_uid=?", (uid,)).fetchone()
            outcome = {**dict(row), "disposition": "CREATED"}
        for artifact in artifact_rows:
            conn.execute(
                """
                INSERT OR IGNORE INTO bench_round_artifacts(
                    round_uid, artifact_sha256, member_path, artifact_role
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    uid,
                    str(artifact["sha256"]).lower(),
                    str(artifact.get("member_path") or ""),
                    str(artifact.get("artifact_role") or "evidence"),
                ),
            )
        return outcome

    def ingest_round(
        self, record: Mapping[str, Any], artifacts: Iterable[Mapping[str, Any]],
        *, allow_artifact_upgrade: bool = False, allow_metadata_enrichment: bool = False,
    ) -> Mapping[str, Any]:
        with self.transaction(immediate=True) as conn:
            return self.ingest_round_in_conn(conn, record, artifacts, allow_artifact_upgrade=allow_artifact_upgrade, allow_metadata_enrichment=allow_metadata_enrichment)

    def ingest_batch(
        self, batch_id: str, rounds: Iterable[tuple[Mapping[str, Any], Iterable[Mapping[str, Any]]]],
        *, allow_artifact_upgrade: bool = False, allow_metadata_enrichment: bool = False,
    ) -> list[Mapping[str, Any]]:
        """Commit every round and the final batch status in one SQLite transaction."""
        outcomes: list[Mapping[str, Any]] = []
        with self.transaction(immediate=True) as conn:
            for record, artifacts in rounds:
                outcomes.append(self.ingest_round_in_conn(conn, record, artifacts, allow_artifact_upgrade=allow_artifact_upgrade, allow_metadata_enrichment=allow_metadata_enrichment))
            updated = conn.execute(
                "UPDATE ingestion_batches SET status='COMMITTED', completed_at=? WHERE batch_id=?",
                (_now(), batch_id),
            )
            if updated.rowcount != 1:
                raise RoundConflict(f"batch does not exist: {batch_id}", code="BATCH_CONFLICT")
        return outcomes

    @staticmethod
    def _perf_identity(record: Mapping[str, Any]) -> str:
        return domain_separated_sha256(
            "analysis-v1",
            {
                "kind": "perf-stage",
                "round_uid": str(record["round_uid"]),
                "calculation_key": str(record["calculation_key"]),
                "suite_name": str(record["suite_name"]),
                "stage_name": str(record["stage_name"]),
                "concurrency": int(record["concurrency"]),
            },
        )

    def record_perf_stage(self, record: Mapping[str, Any]) -> Mapping[str, Any]:
        data = dict(record)
        data["token_events_zero_count"] = int(data.get("token_events_zero_count") or 0)
        data["calculation_key"] = str(data.get("calculation_key") or calculation_key(
            processor_version=str(data.get("processor_version") or "unknown"),
            formula_version=str(data.get("formula_version") or "unknown"),
            input_shas=[str(data.get("source_artifact_sha256") or "")],
        ))
        uid = str(data.get("stage_uid") or self._perf_identity(data))
        metric_names = (
            "ok_count", "total_count", "error_count", "wall_sec", "ttft_p50_ms", "ttft_p95_ms",
            "ttft_avg_ms", "tpot_p50_ms", "tpot_p95_ms", "cold_ttft_avg_ms", "warm_ttft_p50_ms",
            "warm_tpot_p50_ms", "wall_tps", "avg_prompt_tokens", "avg_output_tokens",
            "med_output_tokens", "cache_hit_rate", "warm_cache_hit_rate", "token_events_zero_count",
            "tpot_reliability", "h1_tpot_p50_ms", "h2_tpot_p50_ms",
        )
        with self.transaction(immediate=True) as conn:
            existing = conn.execute("SELECT * FROM bench_perf_stages WHERE stage_uid=?", (uid,)).fetchone()
            if existing:
                if any(existing[name] != data.get(name) for name in metric_names):
                    raise NonDeterministicAnalysis(f"NON_DETERMINISTIC_ANALYSIS for {uid}")
                return {**dict(existing), "disposition": "NO_CHANGE"}
            conn.execute(
                """
                INSERT INTO bench_perf_stages(
                    stage_uid, round_uid, calculation_key, processor_version, formula_version,
                    suite_name, stage_name, concurrency, ok_count, total_count, error_count,
                    wall_sec, ttft_p50_ms, ttft_p95_ms, ttft_avg_ms, tpot_p50_ms, tpot_p95_ms,
                    cold_ttft_avg_ms, warm_ttft_p50_ms, warm_tpot_p50_ms, wall_tps,
                    avg_prompt_tokens, avg_output_tokens, med_output_tokens, cache_hit_rate,
                    warm_cache_hit_rate, token_events_zero_count, tpot_reliability,
                    h1_tpot_p50_ms, h2_tpot_p50_ms, finish_reason_json, errors_summary_json,
                    source_artifact_sha256, computed_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?
                )
                """,
                (
                    uid, data["round_uid"], data["calculation_key"],
                    str(data.get("processor_version") or ""),
                    str(data.get("formula_version") or ""),
                    str(data.get("suite_name") or ""),
                    str(data.get("stage_name") or ""),
                    int(data.get("concurrency") or 1),
                    int(data.get("ok_count") or 0),
                    int(data.get("total_count") or 0),
                    int(data.get("error_count") or 0),
                    *(data.get(name) for name in metric_names[3:]),
                    _json_text(data.get("finish_reason_json"), default={}),
                    _json_text(data.get("errors_summary_json"), default=[]),
                    str(data.get("source_artifact_sha256") or "").lower(),
                    str(data.get("computed_at") or _now()),
                ),
            )
            row = conn.execute("SELECT * FROM bench_perf_stages WHERE stage_uid=?", (uid,)).fetchone()
        return {**dict(row), "disposition": "CREATED"}

    @staticmethod
    def _intel_identity(record: Mapping[str, Any]) -> str:
        return domain_separated_sha256(
            "analysis-v1",
            {
                "kind": "intel-result",
                "round_uid": str(record["round_uid"]),
                "calculation_key": str(record["calculation_key"]),
                "suite_name": str(record["suite_name"]),
                "scorer_version": str(record["scorer_version"]),
            },
        )

    def record_intel_result(self, record: Mapping[str, Any]) -> Mapping[str, Any]:
        data = dict(record)
        if data.get("intel_score") is None and data.get("pass_rate") is not None:
            data["intel_score"] = round(float(data["pass_rate"]) * 100.0, 2)
        data["calculation_key"] = str(data.get("calculation_key") or calculation_key(
            processor_version=str(data.get("scorer_version") or "unknown"),
            formula_version=str(data.get("threshold_policy_version") or "unknown"),
            input_shas=[str(data.get("source_artifact_sha256") or "")],
        ))
        uid = str(data.get("result_uid") or self._intel_identity(data))
        scalar_names = (
            "total_count", "http_ok_count", "passed_count", "pass_rate", "intel_score", "coded_count",
            "coded_pass_rate", "truncated_count", "empty_content_count", "think_tag_leak_count",
            "avg_output_tokens", "verdict",
        )
        with self.transaction(immediate=True) as conn:
            existing = conn.execute("SELECT * FROM bench_intel_results WHERE result_uid=?", (uid,)).fetchone()
            if existing:
                if any(existing[name] != data.get(name) for name in scalar_names):
                    raise NonDeterministicAnalysis(f"NON_DETERMINISTIC_ANALYSIS for {uid}")
                return {**dict(existing), "disposition": "NO_CHANGE"}
            conn.execute(
                """
                INSERT INTO bench_intel_results(
                    result_uid, round_uid, calculation_key, suite_name, scorer_version,
                    total_count, http_ok_count, passed_count, pass_rate, intel_score, coded_count, coded_pass_rate,
                    truncated_count, empty_content_count, think_tag_leak_count, avg_output_tokens,
                    breakdown_json, threshold_policy_version, verdict, source_artifact_sha256, scored_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid, data["round_uid"], data["calculation_key"],
                    str(data.get("suite_name") or ""),
                    str(data.get("scorer_version") or ""),
                    int(data.get("total_count") or 0),
                    int(data.get("http_ok_count") or 0),
                    int(data.get("passed_count") or 0),
                    data.get("pass_rate"),
                    data.get("intel_score"),
                    data.get("coded_count"),
                    data.get("coded_pass_rate"),
                    int(data.get("truncated_count") or 0),
                    int(data.get("empty_content_count") or 0),
                    int(data.get("think_tag_leak_count") or 0),
                    data.get("avg_output_tokens"),
                    _json_text(data.get("breakdown_json"), default={}),
                    str(data.get("threshold_policy_version") or ""),
                    str(data.get("verdict") or "INCONCLUSIVE"),
                    str(data.get("source_artifact_sha256") or "").lower(),
                    str(data.get("scored_at") or _now()),
                ),
            )
            row = conn.execute("SELECT * FROM bench_intel_results WHERE result_uid=?", (uid,)).fetchone()
        return {**dict(row), "disposition": "CREATED"}

    def seal_revision(
        self,
        record: Mapping[str, Any],
        arms: Iterable[Mapping[str, Any]],
    ) -> Mapping[str, Any]:
        arm_rows = [dict(item) for item in arms]
        if not arm_rows:
            raise RevisionConflict("a sealed revision requires at least one arm", code="REVISION_ARMS_REQUIRED")
        try:
            with self.transaction(immediate=True) as conn:
                return seal_revision_row(conn, record, arm_rows)
        except RevisionConstraintError as exc:
            raise RevisionConflict(str(exc), code=exc.code) from exc

    def backup_to(self, target: Path) -> Path:
        destination = Path(target).expanduser().resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            destination.unlink()
        with self.connection() as source, sqlite3.connect(destination) as target_conn:
            source.backup(target_conn)
            target_conn.commit()
        return destination

    def integrity_check(self) -> list[str]:
        with self.connection() as conn:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
        return [str(row[0]) for row in rows if str(row[0]) != "ok"]

    def get_revision(self, revision_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM bench_evidence_revisions WHERE revision_id=?", (revision_id,)
            ).fetchone()
            if not row:
                return None
            arms = conn.execute(
                """
                SELECT a.*, r.arm_code AS round_arm_code, r.round_code, r.round_scope,
                       r.stack_sha256, r.config_sha256
                FROM bench_revision_arms a
                JOIN bench_rounds r ON r.round_uid = a.round_uid
                WHERE a.revision_id=?
                ORDER BY a.arm_role, a.arm_code, a.segment_role
                """,
                (revision_id,),
            ).fetchall()
        result = dict(row)
        result["arms"] = [dict(item) for item in arms]
        return result

    def list_perf_stages(self, round_uid: str, calculation_key: str | None = None) -> list[dict[str, Any]]:
        with self.connection() as conn:
            if calculation_key:
                rows = conn.execute(
                    "SELECT * FROM bench_perf_stages WHERE round_uid=? AND calculation_key=? ORDER BY suite_name, stage_name, concurrency",
                    (round_uid, calculation_key),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM bench_perf_stages WHERE round_uid=? ORDER BY calculation_key, suite_name, stage_name, concurrency",
                    (round_uid,),
                ).fetchall()
        return [dict(item) for item in rows]

    def list_round_artifacts(self, round_uid: str) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT a.*, e.storage_key, e.media_type, e.byte_size, e.redaction_policy_version,
                       e.created_at
                FROM bench_round_artifacts a
                JOIN evidence_artifacts e ON e.sha256 = a.artifact_sha256
                WHERE a.round_uid=?
                ORDER BY a.member_path, a.artifact_role
                """,
                (round_uid,),
            ).fetchall()
        return [dict(item) for item in rows]

    def get_round(self, round_uid: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM bench_rounds WHERE round_uid=?", (round_uid,)).fetchone()
        return dict(row) if row else None

    def describe_round(self, round_uid: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                """
                SELECT r.*, s.engine_name, s.engine_version, s.model_name, s.model_path,
                       s.python_version,
                       s.version_status, s.stack_sha256,
                       c.served_model_name, c.tp_size, c.dp_size, c.ep_size, c.pp_size,
                       c.speculative_algorithm, c.speculative_num_draft_tokens, c.speculative_block_size,
                       h.server_code, h.observed_model, h.card_count
                FROM bench_rounds r
                JOIN sw_stack_versions s ON s.stack_sha256 = r.stack_sha256
                JOIN instance_config_snapshots c ON c.config_sha256 = r.config_sha256
                LEFT JOIN hw_observations h ON h.observation_sha256 = r.server_observation_sha256
                WHERE r.round_uid=?
                """,
                (round_uid,),
            ).fetchone()
        return dict(row) if row else None

    def list_intel_results(self, round_uid: str, calculation_key: str | None = None) -> list[dict[str, Any]]:
        with self.connection() as conn:
            if calculation_key:
                rows = conn.execute(
                    "SELECT * FROM bench_intel_results WHERE round_uid=? AND calculation_key=? ORDER BY suite_name, scorer_version",
                    (round_uid, calculation_key),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM bench_intel_results WHERE round_uid=? ORDER BY calculation_key, suite_name, scorer_version",
                    (round_uid,),
                ).fetchall()
        return [dict(item) for item in rows]

    def list_referenced_artifact_shas(self) -> set[str]:
        with self.connection() as conn:
            rows = conn.execute("SELECT sha256 FROM evidence_artifacts").fetchall()
        return {str(row[0]).lower() for row in rows}

    def gc_unreferenced_objects(
        self,
        vault: Any,
        *,
        grace_period_sec: float = 86_400.0,
        now_ts: float | None = None,
    ) -> list[str]:
        """Recheck database references under the writer lock before deleting vault objects."""
        with self.transaction(immediate=True) as conn:
            references = {str(row[0]).lower() for row in conn.execute("SELECT sha256 FROM evidence_artifacts")}
            return list(
                vault.gc_unreferenced(
                    references,
                    grace_period_sec=grace_period_sec,
                    now_ts=now_ts,
                )
            )

    def list_vault_artifacts(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT sha256, byte_size, redaction_policy_version FROM evidence_artifacts ORDER BY sha256"
            ).fetchall()
        return [dict(item) for item in rows]

    def table_counts(self) -> dict[str, int]:
        tables = ("evidence_artifacts", "ingestion_batches", "hw_observations", "sw_stack_versions", "instance_config_snapshots", "bench_campaigns", "bench_rounds", "bench_round_artifacts", "bench_perf_stages", "bench_intel_results", "bench_evidence_revisions", "bench_revision_arms")
        with self.connection() as conn:
            return {name: int(conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0]) for name in tables}
