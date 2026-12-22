"""Evidence Warehouse, vault isolation and publication/v2 contract tests."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import sqlite3
import tarfile
from pathlib import Path

import pytest

from inferbench.adapters.analysis.intel_scorer import IntelSandboxScorer
from inferbench.adapters.analysis.warehouse_bundle import WarehouseAnalyzer, WarehouseBundleIngestor
from inferbench.adapters.ledger.publication_bridge import (
    CONTRACT_VERSION,
    PublicationBridge,
    build_revision_publication,
    validate_publication_document,
)
from inferbench.adapters.storage.evidence_vault import LocalEvidenceVault
from inferbench.adapters.storage.warehouse_sqlite import (
    RevisionConflict,
    SqliteEvidenceWarehouse,
)
from inferbench.domain.evidence import (
    canonical_json_bytes,
    domain_separated_sha256,
    publication_document_sha256,
    round_uid,
    stack_sha256,
)

_COMPARISON_BASIS = {
    "workload_signature": "coding_64k:c8:warm",
    "metric_definitions_version": "metric-definitions-v1",
}


def _archive(path: Path, rounds: list[dict[str, object]]) -> Path:
    files: dict[str, bytes] = {}
    round_manifest: list[dict[str, object]] = []
    for spec in rounds:
        arm = str(spec["arm_code"])
        rcode = str(spec["round_code"])
        rel = f"rounds/{arm}/{rcode}/perf_metrics.json"
        ok_count = int(spec["ok_count"]) if "ok_count" in spec else 96
        wall_tps = float(spec["wall_tps"]) if "wall_tps" in spec else 100.0
        config: dict[str, object] = {
            "served_model_name": "model-a",
            "tp_size": 4,
            "dp_size": 1,
            "ep_size": 1,
            "pp_size": 1,
        }
        config.update(dict(spec.get("config_overrides") or {}))
        stack: dict[str, object] = {
            "engine_name": "sglang",
            "engine_version": "0.5.18",
            "version_status": str(spec.get("version_status") or "verified"),
            "model_name": "model-a",
            "model_path": "/models/model-a",
            "python_version": str(spec["python_version"]) if "python_version" in spec else "3.12",
        }
        stack.update(dict(spec.get("stack_overrides") or {}))
        payload = {
            "suite_name": str(spec.get("suite_name") or "coding"),
            "stage_name": str(spec.get("stage_name") or "warm"),
            "concurrency": 8,
            "ok_count": ok_count,
            "error_count": 0,
            "wall_tps": wall_tps,
            "ttft_p95_ms": float(spec.get("ttft_p95_ms") or 800.0),
            "tpot_p95_ms": float(spec.get("tpot_p95_ms") or 20.0),
            "token_events_zero_count": int(spec.get("token_events_zero_count") or 0),
            "config": config,
            "stack": stack,
            "hw_observation": {
                "server_code": str(spec.get("server_code") or "HG-230"),
                "observed_vendor": "hygon",
                "observed_model": "BW1100",
                "card_count": 4,
            },
        }
        if spec.get("secret"):
            payload["api_key"] = str(spec["secret"])
        data = canonical_json_bytes(payload)
        files[rel] = data
        round_manifest.append(
            {
                "campaign_id": "EXP-2026W51-011",
                "arm_code": arm,
                "round_code": rcode,
                "round_scope": str(spec.get("round_scope") or "full"),
                "declared_variations_json": list(spec.get("declared_variations") or []),
                "spec_decode_counters_json": dict(spec.get("spec_decode_counters") or {}),
                "files": [{"path": rel, "role": "perf_source"}],
            }
        )
    manifest = {
        "schema_version": "inferbench.export.v1",
        "generated_at": "2026-12-21T13:00:00Z",
        "files": [
            {"path": rel, "sha256": hashlib.sha256(data).hexdigest()}
            for rel, data in sorted(files.items())
        ],
        "rounds": round_manifest,
    }
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    with tarfile.open(path, "w:gz") as tar:
        for rel, data in sorted(files.items()):
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        info = tarfile.TarInfo("manifest.json")
        info.size = len(manifest_bytes)
        tar.addfile(info, io.BytesIO(manifest_bytes))
    return path


def _ingest(
    tmp_path: Path,
    *,
    suffix: str = "1",
    perf_value: float = 100.0,
    rounds: list[dict[str, object]] | None = None,
    batch_id: str = "",
) -> tuple[SqliteEvidenceWarehouse, LocalEvidenceVault, Path, dict[str, object]]:
    warehouse = SqliteEvidenceWarehouse(tmp_path / "warehouse" / f"evidence-{suffix}.db")
    warehouse.migrate()
    vault = LocalEvidenceVault(tmp_path / "evidence")
    archive = _archive(
        tmp_path / f"handback-{suffix}.tar.gz",
        rounds
        or [
            {"arm_code": "arm_b", "round_code": "r5", "wall_tps": perf_value},
            {"arm_code": "arm_a", "round_code": "r6", "wall_tps": perf_value + 50},
        ],
    )
    result = WarehouseBundleIngestor(warehouse, vault).ingest_archive(
        archive,
        work_dir=tmp_path / f"work-{suffix}",
        batch_id=batch_id or f"batch-{suffix}",
        campaign_id="EXP-2026W51-011",
        week_code="2026-W51",
        resource_id="svc:gen-studio:ds-v4",
    )
    return warehouse, vault, archive, result


def test_migration_creates_expected_tables_and_pragmas(tmp_path: Path) -> None:
    warehouse = SqliteEvidenceWarehouse(tmp_path / "warehouse.db")
    warehouse.migrate()
    assert warehouse.schema_version() == "002_benchmark_warehouse"
    assert warehouse.integrity_check() == []
    counts = warehouse.table_counts()
    assert len(counts) == 12
    with warehouse.connection() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_same_basename_in_different_rounds_is_retained_and_raw_archive_stays_quarantined(tmp_path: Path) -> None:
    warehouse, vault, archive, result = _ingest(tmp_path)
    assert result["ok"] is True
    assert result["round_count"] == 2
    with warehouse.connection() as conn:
        assert conn.execute("SELECT count(*) FROM bench_rounds").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM bench_round_artifacts WHERE artifact_role='perf_source'").fetchone()[0] == 2
    archive_sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert (vault.quarantine_root / archive_sha[:2] / archive_sha).is_file()
    with pytest.raises(FileNotFoundError):
        vault.read(archive_sha)
    with warehouse.connection() as conn:
        assert conn.execute("SELECT count(*) FROM evidence_artifacts WHERE sha256=?", (archive_sha,)).fetchone()[0] == 0


def test_manifest_retry_is_no_change_and_identical_round_payloads_reuse_content(tmp_path: Path) -> None:
    rounds = [
        {"arm_code": "arm_b", "round_code": "r5", "wall_tps": 100.0},
        {"arm_code": "arm_a", "round_code": "r6", "wall_tps": 100.0},
    ]
    warehouse, vault, archive, first = _ingest(tmp_path, rounds=rounds)
    assert first["disposition"] == "CREATED"
    with warehouse.connection() as conn:
        shared = conn.execute(
            """
            SELECT a.sha256, COUNT(DISTINCT ra.round_uid) AS round_count
              FROM evidence_artifacts a
              JOIN bench_round_artifacts ra ON ra.artifact_sha256 = a.sha256
             WHERE ra.artifact_role = 'perf_source'
             GROUP BY a.sha256
            HAVING COUNT(DISTINCT ra.round_uid) = 2
            """
        ).fetchall()
    assert len(shared) == 1

    before = warehouse.table_counts()
    retried = WarehouseBundleIngestor(warehouse, vault).ingest_archive(
        archive,
        work_dir=tmp_path / "retry-work",
        batch_id="batch-retry",
        campaign_id="EXP-2026W51-011",
        week_code="2026-W51",
        resource_id="svc:gen-studio:ds-v4",
    )
    assert retried["ok"] is True
    assert retried["disposition"] == "NO_CHANGE"
    assert retried["batch_id"] == "batch-1"
    assert warehouse.table_counts() == before


def test_incomplete_batch_resumes_original_id_until_committed(tmp_path: Path) -> None:
    warehouse, vault, archive, first = _ingest(tmp_path, batch_id="batch-resume")
    assert first["disposition"] == "CREATED"
    with warehouse.transaction(immediate=True) as conn:
        conn.execute(
            "UPDATE ingestion_batches SET status='PARSED', completed_at='' WHERE batch_id=?",
            ("batch-resume",),
        )

    resumed = WarehouseBundleIngestor(warehouse, vault).ingest_archive(
        archive,
        work_dir=tmp_path / "resume-work",
        batch_id="batch-replacement-must-not-be-used",
        campaign_id="EXP-2026W51-011",
        week_code="2026-W51",
        resource_id="svc:gen-studio:ds-v4",
    )

    assert resumed["ok"] is True
    assert resumed["disposition"] == "RESUMED"
    assert resumed["batch_id"] == "batch-resume"
    assert resumed["round_count"] == 2
    with warehouse.connection() as conn:
        rows = conn.execute("SELECT batch_id, status FROM ingestion_batches").fetchall()
    assert [tuple(row) for row in rows] == [("batch-resume", "COMMITTED")]


def test_round_conflict_is_reported_without_overwriting(tmp_path: Path) -> None:
    warehouse, vault, archive, first = _ingest(tmp_path)
    assert first["ok"] is True
    conflicting = _archive(
        tmp_path / "conflict.tar.gz",
        [
            {"arm_code": "arm_b", "round_code": "r5", "wall_tps": 999.0},
            {"arm_code": "arm_a", "round_code": "r6", "wall_tps": 150.0},
        ],
    )
    result = WarehouseBundleIngestor(warehouse, vault).ingest_archive(
        conflicting,
        work_dir=tmp_path / "conflict-work",
        batch_id="batch-conflict",
        campaign_id="EXP-2026W51-011",
        week_code="2026-W51",
        resource_id="svc:gen-studio:ds-v4",
    )
    assert result["ok"] is False
    assert any(item["code"] == "ROUND_CONFLICT" for item in result["errors"])
    retry = WarehouseBundleIngestor(warehouse, vault).ingest_archive(
        conflicting,
        work_dir=tmp_path / "conflict-retry-work",
        batch_id="batch-conflict-retry",
        campaign_id="EXP-2026W51-011",
        week_code="2026-W51",
        resource_id="svc:gen-studio:ds-v4",
    )
    assert retry["ok"] is False
    assert retry["disposition"] == "RESUMED"
    assert retry["batch_id"] == "batch-conflict"
    assert any(item["code"] == "ROUND_CONFLICT" for item in retry["errors"])
    with warehouse.connection() as conn:
        assert conn.execute("SELECT count(*) FROM bench_rounds").fetchone()[0] == 2


def test_dq1_and_dq3_block_pass_revision_for_missing_versions_or_unreliable_tpot(tmp_path: Path) -> None:
    missing = _ingest(
        tmp_path,
        suffix="missing",
        rounds=[
            {"arm_code": "base", "round_code": "r1", "python_version": "", "wall_tps": 100.0},
            {"arm_code": "cand", "round_code": "r1", "python_version": "", "wall_tps": 150.0},
        ],
    )
    warehouse, vault, _archive_path, result = missing
    by_arm = {str(item["arm_code"]): item for item in result["rounds"]}
    analyzer = WarehouseAnalyzer(warehouse, vault)
    missing_arms = []
    for role, arm_code in (("baseline", "base"), ("recommended_candidate", "cand")):
        uid = str(by_arm[arm_code]["round_uid"])
        stage = analyzer.analyze_round(uid)["perf_stages"][0]
        missing_arms.append(
            {
                "arm_role": role,
                "arm_code": arm_code,
                "segment_role": "full",
                "round_uid": uid,
                "calculation_key": stage["calculation_key"],
            }
        )
    with pytest.raises(RevisionConflict) as missing_exc:
        warehouse.seal_revision(
            {"campaign_id": "EXP-2026W51-011", "gate_status": "PASS", "gate_policy_version": "gate-v1"},
            missing_arms,
        )
    assert missing_exc.value.code == "DQ-1_VERSION"

    unreliable = _ingest(
        tmp_path,
        suffix="unreliable",
        rounds=[
            {"arm_code": "base", "round_code": "r1", "wall_tps": 100.0, "token_events_zero_count": 6},
            {"arm_code": "cand", "round_code": "r1", "wall_tps": 150.0, "token_events_zero_count": 6},
        ],
    )
    warehouse, vault, _archive_path, result = unreliable
    by_arm = {str(item["arm_code"]): item for item in result["rounds"]}
    analyzer = WarehouseAnalyzer(warehouse, vault)
    unreliable_arms = []
    for role, arm_code in (("baseline", "base"), ("recommended_candidate", "cand")):
        uid = str(by_arm[arm_code]["round_uid"])
        stage = analyzer.analyze_round(uid)["perf_stages"][0]
        assert stage["tpot_reliability"] == "buffered_distorted"
        unreliable_arms.append(
            {
                "arm_role": role,
                "arm_code": arm_code,
                "segment_role": "full",
                "round_uid": uid,
                "calculation_key": stage["calculation_key"],
            }
        )
    with pytest.raises(RevisionConflict) as unreliable_exc:
        warehouse.seal_revision(
            {"campaign_id": "EXP-2026W51-011", "gate_status": "PASS", "gate_policy_version": "gate-v1"},
            unreliable_arms,
        )
    assert unreliable_exc.value.code == "DQ-3_TPOT_RELIABILITY"


def test_tpot_zero_token_event_ratio_exactly_five_percent_is_reliable(tmp_path: Path) -> None:
    warehouse, vault, _archive_path, result = _ingest(
        tmp_path,
        rounds=[
            {
                "arm_code": "base",
                "round_code": "r1",
                "ok_count": 80,
                "token_events_zero_count": 4,
                "wall_tps": 100.0,
            }
        ],
    )
    uid = str(result["rounds"][0]["round_uid"])
    stage = WarehouseAnalyzer(warehouse, vault).analyze_round(uid)["perf_stages"][0]
    assert stage["tpot_reliability"] == "reliable"


def test_dq2_records_declared_and_unintended_variations(tmp_path: Path) -> None:
    warehouse, _vault, _archive_path, result = _ingest(
        tmp_path,
        rounds=[
            {"arm_code": "base", "round_code": "r1", "wall_tps": 100.0},
            {
                "arm_code": "cand",
                "round_code": "r1",
                "wall_tps": 150.0,
                "config_overrides": {"tp_size": 8},
                "stack_overrides": {"engine_version": "0.5.19"},
                "declared_variations": ["tp_size"],
            },
        ],
    )
    by_arm = {str(item["arm_code"]): item for item in result["rounds"]}
    revision = warehouse.seal_revision(
        {
            "campaign_id": "EXP-2026W51-011",
            "gate_status": "CONDITIONAL",
            "gate_policy_version": "gate-v1",
            "comparison_basis_json": dict(_COMPARISON_BASIS),
        },
        [
            {
                "arm_role": "baseline",
                "arm_code": "base",
                "segment_role": "full",
                "round_uid": by_arm["base"]["round_uid"],
                "calculation_key": "a" * 64,
            },
            {
                "arm_role": "recommended_candidate",
                "arm_code": "cand",
                "segment_role": "full",
                "round_uid": by_arm["cand"]["round_uid"],
                "calculation_key": "b" * 64,
            },
        ],
    )
    findings = json.loads(str(revision["technical_findings_json"]))
    assert any(item["code"] == "DECLARED_VARIATION" and "config.tp_size" in item["summary"] for item in findings)
    assert any(item["code"] == "UNINTENDED_DRIFT" and "stack.engine_version" in item["summary"] for item in findings)


def test_dq2_flags_spec_decode_counter_contradiction(tmp_path: Path) -> None:
    speculative = {
        "config_overrides": {
            "speculative_algorithm": "dspark",
            "speculative_num_draft_tokens": 5,
        },
        "spec_decode_counters": {"num_drafts_total": 0},
    }
    warehouse, _vault, _archive_path, result = _ingest(
        tmp_path,
        rounds=[
            {"arm_code": "base", "round_code": "r1", "wall_tps": 100.0, **speculative},
            {"arm_code": "cand", "round_code": "r1", "wall_tps": 150.0, **speculative},
        ],
    )
    by_arm = {str(item["arm_code"]): item for item in result["rounds"]}
    revision = warehouse.seal_revision(
        {
            "campaign_id": "EXP-2026W51-011",
            "gate_status": "CONDITIONAL",
            "gate_policy_version": "gate-v1",
            "comparison_basis_json": dict(_COMPARISON_BASIS),
        },
        [
            {
                "arm_role": "baseline",
                "arm_code": "base",
                "segment_role": "full",
                "round_uid": by_arm["base"]["round_uid"],
                "calculation_key": "a" * 64,
            },
            {
                "arm_role": "recommended_candidate",
                "arm_code": "cand",
                "segment_role": "full",
                "round_uid": by_arm["cand"]["round_uid"],
                "calculation_key": "b" * 64,
            },
        ],
    )
    findings = json.loads(str(revision["technical_findings_json"]))
    assert any(
        item["code"] == "UNINTENDED_DRIFT" and "spec_decode.num_drafts_total" in item["summary"]
        for item in findings
    )


def test_revision_constraints_complementary_segments_and_paired_backup_restore(tmp_path: Path) -> None:
    warehouse, vault, _archive_path, result = _ingest(
        tmp_path,
        rounds=[
            {"arm_code": "seg", "round_code": "perf", "round_scope": "perf_only", "wall_tps": 100.0},
            {"arm_code": "seg", "round_code": "intel", "round_scope": "ext_intel_only", "wall_tps": 100.0},
            {"arm_code": "badseg", "round_code": "perf", "round_scope": "perf_only", "wall_tps": 100.0},
            {
                "arm_code": "badseg",
                "round_code": "intel",
                "round_scope": "ext_intel_only",
                "wall_tps": 100.0,
                "config_overrides": {"tp_size": 8},
            },
            {"arm_code": "mix_full", "round_code": "r1", "wall_tps": 100.0},
            {"arm_code": "primary_a", "round_code": "r1", "wall_tps": 100.0},
            {"arm_code": "primary_b", "round_code": "r1", "wall_tps": 100.0},
            {"arm_code": "partial", "round_code": "p1", "round_scope": "partial", "wall_tps": 100.0},
        ],
    )
    rounds = {
        (str(item["arm_code"]), str(item["round_code"])): item
        for item in result["rounds"]
    }
    seg_perf = str(rounds[("seg", "perf")]["round_uid"])
    seg_intel = str(rounds[("seg", "intel")]["round_uid"])
    arms = [
        {
            "arm_role": "context",
            "arm_code": "seg",
            "segment_role": "perf_only",
            "round_uid": seg_perf,
            "calculation_key": "a" * 64,
        },
        {
            "arm_role": "context",
            "arm_code": "seg",
            "segment_role": "ext_intel_only",
            "round_uid": seg_intel,
            "calculation_key": "b" * 64,
        },
    ]
    revision = warehouse.seal_revision(
        {
            "campaign_id": "EXP-2026W51-011",
            "gate_status": "CONDITIONAL",
            "gate_policy_version": "gate-v1",
            "comparison_basis_json": dict(_COMPARISON_BASIS),
        },
        arms,
    )
    revision_id = str(revision["revision_id"])

    snapshot = warehouse.backup_to(tmp_path / "warehouse-backup.db")
    restored = SqliteEvidenceWarehouse(snapshot)
    assert restored.integrity_check() == []
    assert restored.get_revision(revision_id) is not None
    manifest = vault.write_manifest(
        tmp_path / "vault-manifest.json",
        warehouse.list_vault_artifacts(),
        snapshot_id=snapshot.stem,
    )
    assert vault.verify_manifest(manifest) == []

    warehouse.record_perf_stage(
        {
            "round_uid": seg_perf,
            "calculation_key": "c" * 64,
            "processor_version": "perf-v1",
            "formula_version": "formula-v1",
            "suite_name": "coding",
            "stage_name": "warm",
            "concurrency": 8,
            "ok_count": 8,
            "total_count": 8,
            "error_count": 0,
            "tpot_reliability": "reliable",
            "source_artifact_sha256": rounds[("seg", "perf")]["source_artifact_sha256"],
        }
    )
    warehouse.record_intel_result(
        {
            "round_uid": seg_intel,
            "calculation_key": "d" * 64,
            "suite_name": "coding",
            "scorer_version": "intel-v1",
            "total_count": 1,
            "http_ok_count": 1,
            "passed_count": 1,
            "pass_rate": 1.0,
            "threshold_policy_version": "threshold-v1",
            "verdict": "PASS",
            "source_artifact_sha256": rounds[("seg", "intel")]["source_artifact_sha256"],
        }
    )
    with pytest.raises(RevisionConflict) as overlap:
        warehouse.seal_revision(
            {
                "campaign_id": "EXP-2026W51-011",
                "gate_status": "CONDITIONAL",
                "gate_policy_version": "gate-v1",
            },
            arms,
        )
    assert overlap.value.code == "REVISION_SEGMENT_SUITE_OVERLAP"

    insert_arm = """
        INSERT INTO bench_revision_arms(
            revision_id, arm_role, arm_code, segment_role, round_uid, calculation_key
        ) VALUES (?, ?, ?, ?, ?, ?)
    """
    key = "f" * 64
    scope_round = str(rounds[("badseg", "perf")]["round_uid"])
    with pytest.raises(sqlite3.IntegrityError, match="REVISION_SEGMENT_SCOPE_MISMATCH"):
        with warehouse.transaction(immediate=True) as conn:
            conn.execute(insert_arm, (revision_id, "context", "scope", "full", scope_round, key))

    mix_full = str(rounds[("mix_full", "r1")]["round_uid"])
    with pytest.raises(sqlite3.IntegrityError, match="REVISION_FULL_SEGMENT_CONFLICT"):
        with warehouse.transaction(immediate=True) as conn:
            conn.execute(insert_arm, (revision_id, "context", "mix", "full", mix_full, key))
            conn.execute(insert_arm, (revision_id, "context", "mix", "perf_only", scope_round, key))

    primary_one = str(rounds[("primary_a", "r1")]["round_uid"])
    primary_two = str(rounds[("primary_b", "r1")]["round_uid"])
    with pytest.raises(sqlite3.IntegrityError, match="REVISION_MULTIPLE_PRIMARY_ARMS"):
        with warehouse.transaction(immediate=True) as conn:
            conn.execute(insert_arm, (revision_id, "baseline", "primary_a", "full", primary_one, key))
            conn.execute(insert_arm, (revision_id, "baseline", "primary_b", "full", primary_two, key))

    badseg_intel = str(rounds[("badseg", "intel")]["round_uid"])
    with pytest.raises(sqlite3.IntegrityError, match="REVISION_SEGMENT_CONFIG_OR_STACK_DRIFT"):
        with warehouse.transaction(immediate=True) as conn:
            conn.execute(insert_arm, (revision_id, "context", "drift", "perf_only", scope_round, key))
            conn.execute(insert_arm, (revision_id, "context", "drift", "ext_intel_only", badseg_intel, key))


def test_tpot_reliability_boundary_and_versioned_analysis(tmp_path: Path) -> None:
    warehouse, vault, _archive_path, result = _ingest(tmp_path)
    assert result["ok"] is True
    uid = round_uid("EXP-2026W51-011", "arm_b", "r5")
    analyzer = WarehouseAnalyzer(warehouse, vault)
    analyzed = analyzer.analyze_round(uid, processor_version="perf-v1", formula_version="formula-v1")
    assert analyzed["perf_stage_count"] == 1
    assert analyzed["perf_stages"][0]["tpot_reliability"] == "reliable"
    replay = analyzer.analyze_round(uid, processor_version="perf-v1", formula_version="formula-v1")
    assert replay["perf_stages"][0]["disposition"] == "NO_CHANGE"
    other = analyzer.analyze_round(uid, processor_version="perf-v2", formula_version="formula-v1")
    assert other["perf_stages"][0]["calculation_key"] != analyzed["perf_stages"][0]["calculation_key"]


def test_publication_v2_builds_valid_digest_and_never_contains_paths(tmp_path: Path) -> None:
    warehouse, vault, _archive_path, result = _ingest(tmp_path)
    assert result["ok"] is True
    analyzer = WarehouseAnalyzer(warehouse, vault)
    round_b = round_uid("EXP-2026W51-011", "arm_b", "r5")
    round_a = round_uid("EXP-2026W51-011", "arm_a", "r6")
    base = analyzer.analyze_round(round_b)["perf_stages"][0]
    cand = analyzer.analyze_round(round_a)["perf_stages"][0]
    revision = warehouse.seal_revision(
        {
            "campaign_id": "EXP-2026W51-011",
            "gate_status": "PASS",
            "gate_policy_version": "gate-policy-v1",
            "comparison_basis_json": dict(_COMPARISON_BASIS),
            "technical_findings_json": [],
        },
        [
            {"arm_role": "baseline", "arm_code": "arm_b", "segment_role": "full", "round_uid": round_b, "calculation_key": base["calculation_key"]},
            {"arm_role": "recommended_candidate", "arm_code": "arm_a", "segment_role": "full", "round_uid": round_a, "calculation_key": cand["calculation_key"]},
        ],
    )
    document = build_revision_publication(
        warehouse,
        str(revision["revision_id"]),
        producer_instance_id="analysis-workstation-01",
        resource_id="svc:gen-studio:ds-v4",
        stage="S1_topology",
        week_code="2026-W51",
        generated_at="2026-12-21T13:00:00Z",
    )
    assert document["contract_version"] == CONTRACT_VERSION
    assert validate_publication_document(document) == []
    assert document["document_sha256"] == publication_document_sha256(document)
    assert len(canonical_json_bytes(document)) <= 16_384
    assert "/var/" not in json.dumps(document, ensure_ascii=False)
    assert document["producer"]["instance_id"] == "analysis-workstation-01"
    assert len(document["comparisons"]) == 3

    output = tmp_path / "publication.json"
    report = PublicationBridge().export_document(document, out=output)
    assert report["ok"] is True
    assert output.is_file()

    invalid_quality = copy.deepcopy(document)
    invalid_quality["quality_results"] = [
        {
            "suite_code": "coding",
            "scorer_version": "intel-v1",
            "total_count": 10,
            "http_ok_count": 5,
            "passed_count": 6,
            "pass_rate": 0.6,
            "verdict": "FAIL",
            "threshold_policy_version": "threshold-v1",
            "evidence_ref": "sha256:" + "a" * 64,
        }
    ]
    quality_errors = validate_publication_document(invalid_quality)
    assert any(error.startswith("DQ4_PASSED_EXCEEDS_HTTP_OK:") for error in quality_errors)


def test_canonical_hash_is_domain_separated_and_compatible_with_contract_example() -> None:
    value = {"b": [2, 1], "a": "中文"}
    assert canonical_json_bytes(value) == b'{"a":"\xe4\xb8\xad\xe6\x96\x87","b":[2,1]}'
    assert domain_separated_sha256("round-v1", value) != domain_separated_sha256("config-v1", value)
    doc = {
        "contract_version": "tuning-evidence-publication/v2",
        "producer": {"instance_id": "analysis-workstation-01", "warehouse_schema_version": "002_benchmark_warehouse", "generated_at": "2026-12-21T13:00:00Z"},
        "publication_id": "analysis-workstation-01:EXP-2026W51-011:rev1",
        "campaign_id": "EXP-2026W51-011",
        "summary_revision": 1,
        "supersedes_summary_sha256": "",
        "dedupe_key": "inferbench:analysis-workstation-01:EXP-2026W51-011",
        "week_code": "2026-W51",
        "resource_id": "svc:gen-studio:ds-v4",
        "stage": "S1_topology",
        "baseline_spec_summary": {"arm_code": "arm_b", "round_uids": ["a" * 64], "engine": "SGLang 0.5.18", "topology": "TP4", "server_code": "HG-230"},
        "candidate_spec_summary": {"arm_code": "arm_e", "round_uids": ["b" * 64], "engine": "SGLang 0.5.18", "topology": "TP4", "server_code": "HG-235"},
        "comparisons": [{"metric_code": "output_tps", "scenario_key": "coding:c8:warm", "unit": "tok/s", "aggregation": "mean", "baseline": 1.0, "candidate": 2.0, "delta": 1.0, "delta_pct": 100.0, "baseline_n": 10, "candidate_n": 10, "reliability": "reliable", "evidence_refs": ["sha256:" + "c" * 64]}],
        "quality_results": [],
        "technical_gate": {"status": "PASS", "policy_version": "gate-policy-v1", "findings": []},
        "risk_flags": [],
        "references": {"report_artifact_sha256": "d" * 64, "evidence_refs": ["sha256:" + "c" * 64]},
    }
    doc["document_sha256"] = publication_document_sha256(doc)
    assert validate_publication_document(doc) == []
    assert stack_sha256({"engine_version": "1.0", "version_status": "verified"}) == stack_sha256(
        {"engine_version": "1.0", "version_status": "inferred"}
    )


def test_intel_scorer_keeps_http_ok_and_passed_counts_separate() -> None:
    result = IntelSandboxScorer().score_intel_records(
        [
            {"dimension": "general", "expected": "ok", "answer": "ok", "http_status": 200},
            {"dimension": "general", "expected": "ok", "answer": "wrong", "http_status": 200},
            {"dimension": "general", "expected": "ok", "answer": "ok", "http_status": 500},
        ],
        source_sha256="a" * 64,
    )
    assert result["total_count"] == 3
    assert result["http_ok_count"] == 2
    assert result["passed_count"] == 1
    assert result["pass_rate"] == 0.3333
    assert result["verdict"] == "FAIL"
