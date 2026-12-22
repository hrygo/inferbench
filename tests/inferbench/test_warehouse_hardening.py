"""Regression tests for InferBench PR #1 P1/P2 hardening fixes."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import tarfile
import time
from pathlib import Path

import pytest

from inferbench.adapters.analysis.bundle_ingestor import BundleIngestor
from inferbench.adapters.analysis.intel_scorer import IntelSandboxScorer
from inferbench.adapters.analysis.warehouse_bundle import WarehouseAnalyzer, WarehouseBundleIngestor
from inferbench.adapters.ledger.publication_bridge import (
    build_revision_publication,
    validate_publication_document,
)
from inferbench.adapters.storage.evidence_vault import (
    EvidenceIntegrityError,
    LocalEvidenceVault,
)
from inferbench.adapters.storage.warehouse_sqlite import (
    RevisionConflict,
    SqliteEvidenceWarehouse,
)
from inferbench.domain.evidence import batch_id as make_batch_id
from inferbench.domain.evidence import (
    canonical_json_bytes,
    observation_sha256,
    publication_document_sha256,
    round_uid,
)

_COMPARISON_BASIS = {
    "workload_signature": "coding:c8:warm",
    "metric_definitions_version": "metric-definitions-v1",
}


def _tar_gz_from_files(path: Path, files: dict[str, bytes]) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for rel, data in sorted(files.items()):
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def _make_round_payload(
    *,
    suite_name: str = "coding",
    wall_tps: float = 100.0,
    ok_count: int = 16,
    zero_count: int = 0,
    stages: list[dict[str, object]] | None = None,
    config: dict[str, object] | None = None,
    secret: str = "",
) -> dict[str, object]:
    payload: dict[str, object] = {
        "suite_name": suite_name,
        "stage_name": "warm",
        "concurrency": 8,
        "ok_count": ok_count,
        "error_count": 0,
        "wall_tps": wall_tps,
        "ttft_p95_ms": 800.0,
        "tpot_p95_ms": 20.0,
        "token_events_zero_count": zero_count,
        "config": config
        or {
            "served_model_name": "model-a",
            "tp_size": 4,
            "dp_size": 1,
            "ep_size": 1,
            "pp_size": 1,
        },
        "stack": {
            "engine_name": "sglang",
            "engine_version": "0.5.18",
            "version_status": "verified",
            "model_name": "model-a",
            "model_path": "/models/model-a",
            "python_version": "3.12",
        },
        "hw_observation": {
            "server_code": "HG-230",
            "observed_vendor": "hygon",
            "observed_model": "BW1100",
            "card_count": 4,
        },
    }
    if stages is not None:
        payload["stages"] = stages
    if secret:
        payload["api_key"] = secret
    return payload


def _archive_with_manifest(path: Path, entries: list[tuple[str, str, bytes, dict[str, object]]]) -> Path:
    files: dict[str, bytes] = {}
    round_manifest: dict[tuple[str, str], dict[str, object]] = {}
    for rel, role, data, meta in entries:
        files[rel] = data
        key = (str(meta.get("arm_code") or "arm_a"), str(meta.get("round_code") or "r1"))
        group = round_manifest.setdefault(
            key,
            {
                "campaign_id": str(meta.get("campaign_id") or "EXP-2026W51-011"),
                "arm_code": key[0],
                "round_code": key[1],
                "round_scope": str(meta.get("round_scope") or ""),
                "files": [],
            },
        )
        group["files"].append({"path": rel, "role": role})
    manifest = {
        "schema_version": "inferbench.export.v1",
        "generated_at": "2026-12-21T13:00:00Z",
        "files": [{"path": rel, "sha256": hashlib.sha256(data).hexdigest()} for rel, data in sorted(files.items())],
        "rounds": list(round_manifest.values()),
    }
    files["manifest.json"] = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    return _tar_gz_from_files(path, files)


def test_rev1_to_rev2_auto_chains_supersedes_sha_and_pins_calculation_key(tmp_path: Path) -> None:
    wh = SqliteEvidenceWarehouse(tmp_path / "wh.db")
    wh.migrate()
    vault = LocalEvidenceVault(tmp_path / "evidence")
    stages = [
        {
            "suite_name": "coding",
            "stage_name": "s1",
            "concurrency": 8,
            "ok_count": 20,
            "error_count": 0,
            "wall_tps": 100.0,
            "ttft_p95_ms": 700.0,
            "tpot_p95_ms": 18.0,
            "token_events_zero_count": 0,
        },
        {
            "suite_name": "coding",
            "stage_name": "s2",
            "concurrency": 16,
            "ok_count": 20,
            "error_count": 0,
            "wall_tps": 150.0,
            "ttft_p95_ms": 900.0,
            "tpot_p95_ms": 22.0,
            "token_events_zero_count": 0,
        },
    ]
    archive = _archive_with_manifest(
        tmp_path / "bundle.tar.gz",
        [
            ("rounds/arm_b/r1/perf_a.json", "perf_source", canonical_json_bytes(_make_round_payload(stages=stages)), {"arm_code": "arm_b", "round_code": "r1", "round_scope": "full"}),
            ("rounds/arm_e/r1/perf_a.json", "perf_source", canonical_json_bytes(_make_round_payload(stages=[{**stages[0], "wall_tps": 200.0}, {**stages[1], "wall_tps": 260.0}])), {"arm_code": "arm_e", "round_code": "r1", "round_scope": "full"}),
        ],
    )
    ingested = WarehouseBundleIngestor(wh, vault).ingest_archive(archive, work_dir=tmp_path / "work", batch_id="b1")
    assert ingested["ok"] is True

    analyzer = WarehouseAnalyzer(wh, vault)
    rb = round_uid("EXP-2026W51-011", "arm_b", "r1")
    re_ = round_uid("EXP-2026W51-011", "arm_e", "r1")
    ab1 = analyzer.analyze_round(rb, processor_version="perf-v1")
    ae1 = analyzer.analyze_round(re_, processor_version="perf-v1")
    assert len({s["calculation_key"] for s in ab1["perf_stages"]}) == 1
    assert ab1["calculation_key"] == ab1["perf_stages"][0]["calculation_key"]

    rev1 = wh.seal_revision(
        {
            "campaign_id": "EXP-2026W51-011",
            "gate_status": "PASS",
            "gate_policy_version": "gate-v1",
            "comparison_basis_json": dict(_COMPARISON_BASIS),
        },
        [
            {"arm_role": "baseline", "arm_code": "arm_b", "segment_role": "full", "round_uid": rb, "calculation_key": ab1["calculation_key"]},
            {"arm_role": "recommended_candidate", "arm_code": "arm_e", "segment_role": "full", "round_uid": re_, "calculation_key": ae1["calculation_key"]},
        ],
    )
    basis = json.loads(str(rev1["comparison_basis_json"]))
    assert basis["baseline_round_uids"] == [rb]
    assert basis["candidate_round_uids"] == [re_]
    assert basis["calculation_keys"][rb] == ab1["calculation_key"]

    doc1 = build_revision_publication(
        wh, str(rev1["revision_id"]), producer_instance_id="analysis-01", resource_id="svc:x", stage="S1", week_code="2026-W51"
    )
    assert doc1["references"]["report_artifact_sha256"] == ""
    assert validate_publication_document(doc1) == []

    # Re-analyze with perf-v2; rev1 publication must stay pinned to perf-v1.
    ab2 = analyzer.analyze_round(rb, processor_version="perf-v2")
    ae2 = analyzer.analyze_round(re_, processor_version="perf-v2")
    assert ab2["calculation_key"] != ab1["calculation_key"]

    doc1_replay = build_revision_publication(
        wh, str(rev1["revision_id"]), producer_instance_id="analysis-01", resource_id="svc:x", stage="S1", week_code="2026-W51"
    )
    assert doc1_replay["document_sha256"] == doc1["document_sha256"]

    rev2 = wh.seal_revision(
        {
            "campaign_id": "EXP-2026W51-011",
            "gate_status": "PASS",
            "gate_policy_version": "gate-v1",
            "comparison_basis_json": dict(_COMPARISON_BASIS),
        },
        [
            {"arm_role": "baseline", "arm_code": "arm_b", "segment_role": "full", "round_uid": rb, "calculation_key": ab2["calculation_key"]},
            {"arm_role": "recommended_candidate", "arm_code": "arm_e", "segment_role": "full", "round_uid": re_, "calculation_key": ae2["calculation_key"]},
        ],
    )
    doc2 = build_revision_publication(
        wh, str(rev2["revision_id"]), producer_instance_id="analysis-01", resource_id="svc:x", stage="S1", week_code="2026-W51"
    )
    assert doc2["summary_revision"] == 2
    assert doc2["supersedes_summary_sha256"] == doc1["document_sha256"]
    assert validate_publication_document(doc2) == []


def test_dq3_catches_unreliable_second_stage_in_same_round(tmp_path: Path) -> None:
    wh = SqliteEvidenceWarehouse(tmp_path / "wh.db")
    wh.migrate()
    vault = LocalEvidenceVault(tmp_path / "evidence")
    stages = [
        {"suite_name": "coding", "stage_name": "s1", "concurrency": 8, "ok_count": 20, "error_count": 0, "wall_tps": 100.0, "token_events_zero_count": 0},
        {"suite_name": "coding", "stage_name": "s2", "concurrency": 16, "ok_count": 20, "error_count": 0, "wall_tps": 110.0, "token_events_zero_count": 5},
    ]
    archive = _archive_with_manifest(
        tmp_path / "dq3.tar.gz",
        [("rounds/arm_b/r1/perf.json", "perf_source", canonical_json_bytes(_make_round_payload(stages=stages)), {"arm_code": "arm_b", "round_code": "r1", "round_scope": "full"})],
    )
    WarehouseBundleIngestor(wh, vault).ingest_archive(archive, work_dir=tmp_path / "w", batch_id="b1")
    rb = round_uid("EXP-2026W51-011", "arm_b", "r1")
    analyzed = WarehouseAnalyzer(wh, vault).analyze_round(rb)
    with pytest.raises(RevisionConflict) as exc:
        wh.seal_revision(
            {"campaign_id": "EXP-2026W51-011", "gate_status": "PASS", "gate_policy_version": "gate-v1"},
            [{"arm_role": "baseline", "arm_code": "arm_b", "segment_role": "full", "round_uid": rb, "calculation_key": analyzed["calculation_key"]}],
        )
    assert exc.value.code == "DQ-3_TPOT_RELIABILITY"


def test_atomic_batch_rollback_quarantine_redaction_and_safe_gc(tmp_path: Path) -> None:
    wh = SqliteEvidenceWarehouse(tmp_path / "wh.db")
    wh.migrate()
    vault = LocalEvidenceVault(tmp_path / "evidence")

    # Seed arm_b/r1 so a subsequent batch with arm_a/r1 + conflicting arm_b/r1 must roll back arm_a/r1.
    seed = _archive_with_manifest(
        tmp_path / "seed.tar.gz",
        [("rounds/arm_b/r1/perf.json", "perf_source", canonical_json_bytes(_make_round_payload(wall_tps=100.0)), {"arm_code": "arm_b", "round_code": "r1", "round_scope": "full"})],
    )
    assert WarehouseBundleIngestor(wh, vault).ingest_archive(seed, work_dir=tmp_path / "w1", batch_id="b-seed")["ok"] is True

    conflict = _archive_with_manifest(
        tmp_path / "conflict.tar.gz",
        [
            ("rounds/arm_a/r1/perf.json", "perf_source", canonical_json_bytes(_make_round_payload(wall_tps=120.0)), {"arm_code": "arm_a", "round_code": "r1", "round_scope": "full"}),
            ("rounds/arm_b/r1/perf.json", "perf_source", canonical_json_bytes(_make_round_payload(wall_tps=999.0)), {"arm_code": "arm_b", "round_code": "r1", "round_scope": "full"}),
        ],
    )
    res = WarehouseBundleIngestor(wh, vault).ingest_archive(conflict, work_dir=tmp_path / "w2", batch_id="b-conflict")
    assert res["ok"] is False
    assert wh.table_counts()["bench_rounds"] == 1
    with wh.connection() as conn:
        assert conn.execute("SELECT status FROM ingestion_batches WHERE batch_id='b-conflict'").fetchone()[0] == "FAILED"

    # Secret inside perf_source quarantines the whole batch with 0 committed rounds.
    leaky = _archive_with_manifest(
        tmp_path / "leaky.tar.gz",
        [("rounds/arm_c/r1/perf.json", "perf_source", canonical_json_bytes(_make_round_payload(secret="sk-1234567890abcdef")), {"arm_code": "arm_c", "round_code": "r1", "round_scope": "full"})],
    )
    qres = WarehouseBundleIngestor(wh, vault).ingest_archive(leaky, work_dir=tmp_path / "w3", batch_id="b-leaky")
    assert qres["ok"] is False
    assert qres["disposition"] == "QUARANTINED"
    assert wh.table_counts()["bench_rounds"] == 1
    with wh.connection() as conn:
        assert conn.execute("SELECT status FROM ingestion_batches WHERE batch_id='b-leaky'").fetchone()[0] == "QUARANTINED"

    # Redaction strips sensitive keys from config payloads so safe rounds ingest cleanly.
    cfg_secret = _archive_with_manifest(
        tmp_path / "cfg_secret.tar.gz",
        [(
            "rounds/arm_d/r1/perf.json",
            "perf_source",
            canonical_json_bytes(_make_round_payload(config={"tp_size": 4, "env_sanitized_json": {"OPENAI_API_KEY": "sk-secretsecretsecret"}})),
            {"arm_code": "arm_d", "round_code": "r1", "round_scope": "full"},
        )],
    )
    assert WarehouseBundleIngestor(wh, vault).ingest_archive(cfg_secret, work_dir=tmp_path / "w4", batch_id="b-redact")["ok"] is True

    # put_sanitized(bytes) rejects secret-bearing HTML.
    with pytest.raises(EvidenceIntegrityError, match="SECRET_SCAN_REJECTED"):
        vault.put_sanitized(b"<html>Bearer abcdefghijkl123456</html>", media_type="text/html")

    # Safe GC preserves referenced objects and young orphans, removes expired orphans only.
    orphan = vault.put_sanitized(b"orphan-old", media_type="text/plain")
    young = vault.put_sanitized(b"orphan-young", media_type="text/plain")
    orphan_path = vault.vault_root / orphan["sha256"][:2] / orphan["sha256"]
    old_ts = time.time() - 7200
    os.utime(orphan_path, (old_ts, old_ts))
    referenced = set(wh.list_referenced_artifact_shas())
    assert referenced
    removed = wh.gc_unreferenced_objects(vault, grace_period_sec=3600.0)
    assert orphan["sha256"] in removed
    assert young["sha256"] not in removed
    assert not (referenced & set(removed))


def test_manifest_path_traversal_is_blocked(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    manifest = {
        "schema_version": "inferbench.export.v1",
        "files": [{"path": "../../outside.txt", "sha256": hashlib.sha256(b"secret").hexdigest()}],
    }
    archive = _tar_gz_from_files(tmp_path / "trav.tar.gz", {"manifest.json": json.dumps(manifest).encode("utf-8")})
    with pytest.raises(ValueError, match="path traversal"):
        BundleIngestor().ingest(archive, work_dir=tmp_path / "ext" / "sub")


def test_complementary_segments_perf_overlap_rejected_and_nested_intel_tar_full_scope(tmp_path: Path) -> None:
    wh = SqliteEvidenceWarehouse(tmp_path / "wh.db")
    wh.migrate()
    vault = LocalEvidenceVault(tmp_path / "evidence")

    # Build nested intel_*.tar.gz
    intel_buf = io.BytesIO()
    rec = json.dumps({"dimension": "general", "expected": "ok", "answer": "ok", "http_status": 200}).encode("utf-8")
    with tarfile.open(fileobj=intel_buf, mode="w:gz") as tar:
        info = tarfile.TarInfo("results.jsonl")
        info.size = len(rec)
        tar.addfile(info, io.BytesIO(rec + b"\n"))
    intel_bytes = intel_buf.getvalue()

    # No manifest: rounds/<round>/<arm>/... auto-infers round_scope == 'full'
    raw_bundle = _tar_gz_from_files(
        tmp_path / "nomanifest.tar.gz",
        {
            "rounds/exp011_weekend/arm_b/perf_coding.json": canonical_json_bytes(_make_round_payload(suite_name="coding")),
            "rounds/exp011_weekend/arm_b/intel_core.tar.gz": intel_bytes,
            "rounds/r5/arm_a/perf_coding.json": canonical_json_bytes(_make_round_payload(suite_name="coding")),
            "rounds/r6/arm_a/perf_soak.json": canonical_json_bytes(_make_round_payload(suite_name="soak")),
            "rounds/r6/arm_a/intel_omlx.tar.gz": intel_bytes,
        },
    )
    res = WarehouseBundleIngestor(wh, vault).ingest_archive(
        raw_bundle, work_dir=tmp_path / "w", batch_id="b-nm", campaign_id="EXP-2026W51-011"
    )
    assert res["ok"] is True
    scopes = {(r["arm_code"], r["round_code"]): r["scope"] for r in res["rounds"]}
    assert scopes[("arm_b", "exp011_weekend")] == "full"
    assert scopes[("arm_a", "r5")] == "perf_only"

    # Overlapping perf_stages between perf_only and ext_intel_only must be rejected.
    r_p = round_uid("EXP-2026W51-011", "arm_x", "r5")
    r_i = round_uid("EXP-2026W51-011", "arm_x", "r6")
    seg_archive = _archive_with_manifest(
        tmp_path / "overlap.tar.gz",
        [
            ("rounds/arm_x/r5/perf_coding.json", "perf_source", canonical_json_bytes(_make_round_payload(suite_name="coding")), {"arm_code": "arm_x", "round_code": "r5", "round_scope": "perf_only"}),
            ("rounds/arm_x/r6/perf_coding.json", "perf_source", canonical_json_bytes(_make_round_payload(suite_name="coding")), {"arm_code": "arm_x", "round_code": "r6", "round_scope": "ext_intel_only"}),
        ],
    )
    assert WarehouseBundleIngestor(wh, vault).ingest_archive(seg_archive, work_dir=tmp_path / "wo", batch_id="b-ov")["ok"] is True
    ap = WarehouseAnalyzer(wh, vault).analyze_round(r_p)
    ai = WarehouseAnalyzer(wh, vault).analyze_round(r_i)
    with pytest.raises(RevisionConflict) as exc:
        wh.seal_revision(
            {"campaign_id": "EXP-2026W51-011", "gate_status": "CONDITIONAL", "gate_policy_version": "gate-v1"},
            [
                {"arm_role": "context", "arm_code": "arm_x", "segment_role": "perf_only", "round_uid": r_p, "calculation_key": ap["calculation_key"]},
                {"arm_role": "context", "arm_code": "arm_x", "segment_role": "ext_intel_only", "round_uid": r_i, "calculation_key": ai["calculation_key"]},
            ],
        )
    assert exc.value.code == "REVISION_SEGMENT_SUITE_OVERLAP"


def test_publication_blocks_internal_ids_embedded_paths_and_uses_distinct_domains() -> None:
    assert observation_sha256({"server_code": "HG-230"}) != round_uid("c", "a", "r")
    assert len(make_batch_id("a" * 64, "v1")) == 64

    records = [
        {"dimension": "general", "expected": "ok", "answer": "ok", "http_status": 200}
        for _ in range(99)
    ] + [{"dimension": "general", "expected": "ok", "answer": "bad", "http_status": 200}]
    scorer_res = IntelSandboxScorer().score_intel_records(records, source_sha256="a" * 64)
    assert scorer_res["threshold_policy_version"] == "quality-policy-v1"
    assert scorer_res["verdict"] == "EQUIVALENT"

    doc = {
        "contract_version": "tuning-evidence-publication/v2",
        "producer": {"instance_id": "analysis-01", "warehouse_schema_version": "002_benchmark_warehouse", "generated_at": "2026-12-21T13:00:00Z"},
        "publication_id": "analysis-01:EXP-1:rev1",
        "campaign_id": "EXP-1",
        "summary_revision": 1,
        "supersedes_summary_sha256": "",
        "dedupe_key": "inferbench:analysis-01:EXP-1",
        "week_code": "2026-W51",
        "resource_id": "svc:gen",
        "stage": "S1",
        "baseline_spec_summary": {"arm_code": "a", "round_uids": ["a" * 64], "engine": "sglang", "topology": "TP4", "server_code": "HG-230"},
        "candidate_spec_summary": {"arm_code": "b", "round_uids": ["b" * 64], "engine": "sglang", "topology": "TP4", "server_code": "HG-235"},
        "comparisons": [{"metric_code": "output_tps", "scenario_key": "coding:c8:warm", "unit": "tok/s", "aggregation": "mean", "baseline": 1.0, "candidate": 2.0, "delta": 1.0, "delta_pct": 100.0, "baseline_n": 10, "candidate_n": 10, "reliability": "reliable", "evidence_refs": ["sha256:" + "c" * 64]}],
        "quality_results": [],
        "technical_gate": {"status": "PASS", "policy_version": "gate-v1", "findings": []},
        "risk_flags": [{"severity": "P2", "code": "LEAK", "summary": "see https://github.com/org/repo and /Users/alice/file", "blocking": False, "evidence_ref": "sha256:" + "c" * 64}],
        "references": {"report_artifact_sha256": "", "evidence_refs": ["sha256:" + "c" * 64]},
    }
    bad = copy.deepcopy(doc)
    bad["document_sha256"] = publication_document_sha256(bad)
    errors = validate_publication_document(bad)
    assert "INTERNAL_IDENTIFIER_FORBIDDEN" in errors
    assert any(err.startswith("LOCAL_PATH_FORBIDDEN:") for err in errors)

    think = copy.deepcopy(doc)
    think["risk_flags"][0]["summary"] = "存在 </think> 标记泄漏，需修复后才能进入采纳流程"
    think["document_sha256"] = publication_document_sha256(think)
    assert validate_publication_document(think) == []


def _intel_tar_bytes(records: list[dict[str, object]]) -> bytes:
    payload = "\n".join(json.dumps(item, ensure_ascii=False) for item in records).encode("utf-8") + b"\n"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo("intel_results.jsonl")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


def test_whitelist_sanitizer_redacts_argv_env_and_drops_unknown_fields(tmp_path: Path) -> None:
    wh = SqliteEvidenceWarehouse(tmp_path / "wh.db")
    wh.migrate()
    vault = LocalEvidenceVault(tmp_path / "evidence")
    secret = "sk-live-secret-1234567890abcdef"
    payload = _make_round_payload(
        config={
            "served_model_name": "model-a",
            "tp_size": 4,
            "argv_sanitized_json": ["--model", "model-a", "--api-key", secret, "--tp-size=4"],
            "env_sanitized_json": {
                "CUDA_VISIBLE_DEVICES": "0,1",
                "OPENAI_API_KEY": secret,
                "HF_HOME": "/cache/hf",
            },
        }
    )
    payload["unexpected_internal_field"] = "drop-me"
    archive = _archive_with_manifest(
        tmp_path / "redact.tar.gz",
        [("rounds/arm_a/r1/perf.json", "perf_source", canonical_json_bytes(payload), {"arm_code": "arm_a", "round_code": "r1", "round_scope": "full"})],
    )
    result = WarehouseBundleIngestor(wh, vault).ingest_archive(archive, work_dir=tmp_path / "w", batch_id="b-redact")
    assert result["ok"] is True
    uid = round_uid("EXP-2026W51-011", "arm_a", "r1")
    artifact = next(row for row in wh.list_round_artifacts(uid) if row["artifact_role"] == "perf_source")
    raw = vault.read(str(artifact["artifact_sha256"]))
    assert secret.encode("utf-8") not in raw
    stored = json.loads(raw.decode("utf-8"))
    assert "unexpected_internal_field" not in stored
    config = stored["config"]
    assert config["argv_sanitized_json"] == ["--model", "model-a", "--api-key", "[REDACTED]", "--tp-size=4"]
    assert config["env_sanitized_json"] == {"CUDA_VISIBLE_DEVICES": "0,1", "HF_HOME": "/cache/hf"}


def test_malformed_member_quarantines_batch_without_committing(tmp_path: Path) -> None:
    wh = SqliteEvidenceWarehouse(tmp_path / "wh.db")
    wh.migrate()
    vault = LocalEvidenceVault(tmp_path / "evidence")
    archive = _archive_with_manifest(
        tmp_path / "bad.tar.gz",
        [("rounds/arm_x/r1/perf.json", "perf_source", b"{not-json", {"arm_code": "arm_x", "round_code": "r1", "round_scope": "full"})],
    )
    result = WarehouseBundleIngestor(wh, vault).ingest_archive(archive, work_dir=tmp_path / "w", batch_id="b-bad")
    assert result["ok"] is False
    assert result["disposition"] == "QUARANTINED"
    assert result["blocked"][0]["code"] == "INVALID_PAYLOAD"
    assert wh.table_counts()["bench_rounds"] == 0
    with wh.connection() as conn:
        status = conn.execute("SELECT status FROM ingestion_batches WHERE batch_id='b-bad'").fetchone()[0]
    assert status == "QUARANTINED"


def test_raw_requests_are_projected_to_ttft_tpot_and_wall_tps(tmp_path: Path) -> None:
    wh = SqliteEvidenceWarehouse(tmp_path / "wh.db")
    wh.migrate()
    vault = LocalEvidenceVault(tmp_path / "evidence")
    stage = {
        "suite_name": "coding",
        "stage_name": "warm",
        "concurrency": 8,
        "wall_sec": 2.0,
        "raw_requests": [
            {"ok": True, "ttft_ms": 100.0, "tpot_ms": 10.0, "prompt_tokens": 64, "completion_tokens": 10, "token_events": 10, "finish_reason": "stop"},
            {"ok": True, "ttft_ms": 200.0, "tpot_ms": 14.0, "prompt_tokens": 64, "completion_tokens": 20, "token_events": 20, "finish_reason": "stop"},
            {"ok": True, "ttft_ms": 300.0, "tpot_ms": 18.0, "prompt_tokens": 64, "completion_tokens": 30, "token_events": 30, "finish_reason": "stop"},
            {"ok": False, "ttft_ms": 999.0, "tpot_ms": 99.0, "finish_reason": "error"},
        ],
        "config": {"served_model_name": "model-a", "tp_size": 4},
        "stack": {"engine_name": "sglang", "engine_version": "0.5.18", "version_status": "verified", "model_path": "/models/model-a", "python_version": "3.12"},
        "hw_observation": {"server_code": "HG-230"},
    }
    payload = _make_round_payload(stages=[stage])
    archive = _archive_with_manifest(
        tmp_path / "raw.tar.gz",
        [("rounds/arm_r/r1/perf.json", "perf_source", canonical_json_bytes(payload), {"arm_code": "arm_r", "round_code": "r1", "round_scope": "full"})],
    )
    assert WarehouseBundleIngestor(wh, vault).ingest_archive(archive, work_dir=tmp_path / "w", batch_id="b-raw")["ok"] is True
    uid = round_uid("EXP-2026W51-011", "arm_r", "r1")
    stage = WarehouseAnalyzer(wh, vault).analyze_round(uid)["perf_stages"][0]
    assert stage["ok_count"] == 3
    assert stage["total_count"] == 4
    assert stage["error_count"] == 1
    assert stage["ttft_p50_ms"] == 200.0
    assert stage["ttft_p95_ms"] == 290.0
    assert stage["tpot_p95_ms"] == 17.6
    assert stage["wall_tps"] == 30.0
    assert stage["avg_output_tokens"] == 20.0
    assert stage["med_output_tokens"] == 20.0


def test_ext_intel_segment_performance_stages_enter_publication(tmp_path: Path) -> None:
    wh = SqliteEvidenceWarehouse(tmp_path / "wh.db")
    wh.migrate()
    vault = LocalEvidenceVault(tmp_path / "evidence")
    coding = {"suite_name": "coding", "stage_name": "warm", "concurrency": 8, "ok_count": 20, "error_count": 0, "wall_tps": 100.0, "ttft_p95_ms": 700.0, "tpot_p95_ms": 18.0, "token_events_zero_count": 0}
    soak = {"suite_name": "soak", "stage_name": "warm", "concurrency": 8, "ok_count": 20, "error_count": 0, "wall_tps": 90.0, "ttft_p95_ms": 800.0, "tpot_p95_ms": 19.0, "token_events_zero_count": 0}
    archive = _archive_with_manifest(
        tmp_path / "seg.tar.gz",
        [
            ("rounds/arm_b/r5/perf.json", "perf_source", canonical_json_bytes(_make_round_payload(stages=[coding, soak])), {"arm_code": "arm_b", "round_code": "r5", "round_scope": "full"}),
            ("rounds/arm_a/r5/perf.json", "perf_source", canonical_json_bytes(_make_round_payload(stages=[{**coding, "wall_tps": 200.0}])), {"arm_code": "arm_a", "round_code": "r5", "round_scope": "perf_only"}),
            ("rounds/arm_a/r6/perf.json", "perf_source", canonical_json_bytes(_make_round_payload(stages=[{**soak, "wall_tps": 180.0}])), {"arm_code": "arm_a", "round_code": "r6", "round_scope": "ext_intel_only"}),
            ("rounds/arm_a/r6/intel_omlx.tar.gz", "intel_source", _intel_tar_bytes([{"dimension": "general", "expected": "ok", "answer": "ok", "http_status": 200}]), {"arm_code": "arm_a", "round_code": "r6", "round_scope": "ext_intel_only"}),
        ],
    )
    result = WarehouseBundleIngestor(wh, vault).ingest_archive(archive, work_dir=tmp_path / "w", batch_id="b-seg")
    assert result["ok"] is True
    analyzer = WarehouseAnalyzer(wh, vault)
    rb = round_uid("EXP-2026W51-011", "arm_b", "r5")
    ra5 = round_uid("EXP-2026W51-011", "arm_a", "r5")
    ra6 = round_uid("EXP-2026W51-011", "arm_a", "r6")
    ab = analyzer.analyze_round(rb)
    aa5 = analyzer.analyze_round(ra5)
    aa6 = analyzer.analyze_round(ra6)
    assert {row["suite_name"] for row in aa6["perf_stages"]} == {"soak"}
    revision = wh.seal_revision(
        {
            "campaign_id": "EXP-2026W51-011",
            "gate_status": "CONDITIONAL",
            "gate_policy_version": "gate-v1",
            "comparison_basis_json": dict(_COMPARISON_BASIS),
        },
        [
            {"arm_role": "baseline", "arm_code": "arm_b", "segment_role": "full", "round_uid": rb, "calculation_key": ab["calculation_key"]},
            {"arm_role": "recommended_candidate", "arm_code": "arm_a", "segment_role": "perf_only", "round_uid": ra5, "calculation_key": aa5["calculation_key"]},
            {"arm_role": "recommended_candidate", "arm_code": "arm_a", "segment_role": "ext_intel_only", "round_uid": ra6, "calculation_key": aa6["calculation_key"]},
        ],
    )
    document = build_revision_publication(
        wh, str(revision["revision_id"]), producer_instance_id="analysis-01", resource_id="svc:x", stage="S1", week_code="2026-W51"
    )
    assert validate_publication_document(document) == []
    scenarios = {item["scenario_key"] for item in document["comparisons"]}
    assert {"coding:c8:warm", "soak:c8:warm"} <= scenarios
    assert [item["suite_code"] for item in document["quality_results"]] == ["omlx"]
    assert document["quality_results"][0]["verdict"] == "PASS"


def test_no_rounds_prefix_infers_distinct_round_codes_across_archives(tmp_path: Path) -> None:
    wh = SqliteEvidenceWarehouse(tmp_path / "wh.db")
    wh.migrate()
    vault = LocalEvidenceVault(tmp_path / "evidence")
    r5_archive = _tar_gz_from_files(
        tmp_path / "r5.tar.gz",
        {
            "exp011_weekend_r5/arm_b/perf_coding.json": canonical_json_bytes(_make_round_payload(suite_name="coding", wall_tps=100.0)),
            "exp011_weekend_r5/arm_b/extended/perf_soak.json": canonical_json_bytes(_make_round_payload(suite_name="soak", wall_tps=95.0)),
        },
    )
    r6_archive = _tar_gz_from_files(
        tmp_path / "r6.tar.gz",
        {
            "exp011_weekend_r6/arm_b/perf_coding.json": canonical_json_bytes(_make_round_payload(suite_name="coding", wall_tps=140.0)),
        },
    )
    res5 = WarehouseBundleIngestor(wh, vault).ingest_archive(
        r5_archive, work_dir=tmp_path / "w5", batch_id="b-r5", campaign_id="EXP-2026W51-011"
    )
    res6 = WarehouseBundleIngestor(wh, vault).ingest_archive(
        r6_archive, work_dir=tmp_path / "w6", batch_id="b-r6", campaign_id="EXP-2026W51-011"
    )
    assert res5["ok"] is True
    assert res6["ok"] is True
    assert {(r["arm_code"], r["round_code"]) for r in res5["rounds"]} == {("arm_b", "r5")}
    assert {(r["arm_code"], r["round_code"]) for r in res6["rounds"]} == {("arm_b", "r6")}


def test_round_metadata_preserved_before_whitelist_sanitization(tmp_path: Path) -> None:
    wh = SqliteEvidenceWarehouse(tmp_path / "wh.db")
    wh.migrate()
    vault = LocalEvidenceVault(tmp_path / "evidence")
    payload = _make_round_payload(suite_name="coding")
    payload.update(
        {
            "round_scope": "full",
            "started_at": "2026-12-20T01:00:00Z",
            "ended_at": "2026-12-20T02:00:00Z",
            "declared_variations_json": ["tp_size"],
            "spec_decode_counters_json": {"num_drafts_total": 12},
        }
    )
    archive = _tar_gz_from_files(
        tmp_path / "meta.tar.gz",
        {"exp011_weekend_r5/arm_a/perf_coding.json": canonical_json_bytes(payload)},
    )
    res = WarehouseBundleIngestor(wh, vault).ingest_archive(
        archive, work_dir=tmp_path / "w", batch_id="b-meta", campaign_id="EXP-2026W51-011"
    )
    assert res["ok"] is True
    row = wh.get_round(round_uid("EXP-2026W51-011", "arm_a", "r5"))
    assert row is not None
    assert row["round_scope"] == "full"
    assert row["started_at"] == "2026-12-20T01:00:00Z"
    assert row["ended_at"] == "2026-12-20T02:00:00Z"
    assert json.loads(row["declared_variations_json"]) == ["tp_size"]
    assert json.loads(row["spec_decode_counters_json"]) == {"num_drafts_total": 12}


def test_pass_publication_rejects_low_sample_comparisons(tmp_path: Path) -> None:
    from inferbench.adapters.ledger.publication_bridge import PublicationIncomplete

    wh = SqliteEvidenceWarehouse(tmp_path / "wh.db")
    wh.migrate()
    vault = LocalEvidenceVault(tmp_path / "evidence")
    archive = _archive_with_manifest(
        tmp_path / "low_n.tar.gz",
        [
            ("rounds/arm_b/r1/perf.json", "perf_source", canonical_json_bytes(_make_round_payload(ok_count=4, wall_tps=100.0)), {"arm_code": "arm_b", "round_code": "r1", "round_scope": "full"}),
            ("rounds/arm_e/r1/perf.json", "perf_source", canonical_json_bytes(_make_round_payload(ok_count=4, wall_tps=150.0)), {"arm_code": "arm_e", "round_code": "r1", "round_scope": "full"}),
        ],
    )
    assert WarehouseBundleIngestor(wh, vault).ingest_archive(archive, work_dir=tmp_path / "w", batch_id="b-low")["ok"] is True
    rb = round_uid("EXP-2026W51-011", "arm_b", "r1")
    re_ = round_uid("EXP-2026W51-011", "arm_e", "r1")
    ab = WarehouseAnalyzer(wh, vault).analyze_round(rb)
    ae = WarehouseAnalyzer(wh, vault).analyze_round(re_)
    rev_cond = wh.seal_revision(
        {"campaign_id": "EXP-2026W51-011", "gate_status": "CONDITIONAL", "gate_policy_version": "gate-v1", "comparison_basis_json": dict(_COMPARISON_BASIS)},
        [
            {"arm_role": "baseline", "arm_code": "arm_b", "segment_role": "full", "round_uid": rb, "calculation_key": ab["calculation_key"]},
            {"arm_role": "recommended_candidate", "arm_code": "arm_e", "segment_role": "full", "round_uid": re_, "calculation_key": ae["calculation_key"]},
        ],
    )
    doc = build_revision_publication(
        wh, str(rev_cond["revision_id"]), producer_instance_id="analysis-01", resource_id="svc:x", stage="S1", week_code="2026-W51"
    )
    assert all(item["reliability"] == "insufficient" and item["delta_pct"] is None for item in doc["comparisons"])
    rev_pass = wh.seal_revision(
        {"campaign_id": "EXP-2026W51-011", "gate_status": "PASS", "gate_policy_version": "gate-v1", "comparison_basis_json": dict(_COMPARISON_BASIS)},
        [
            {"arm_role": "baseline", "arm_code": "arm_b", "segment_role": "full", "round_uid": rb, "calculation_key": ab["calculation_key"]},
            {"arm_role": "recommended_candidate", "arm_code": "arm_e", "segment_role": "full", "round_uid": re_, "calculation_key": ae["calculation_key"]},
        ],
    )
    with pytest.raises(PublicationIncomplete, match="DQ_SAMPLE_SIZE_BELOW_MINIMUM"):
        build_revision_publication(
            wh, str(rev_pass["revision_id"]), producer_instance_id="analysis-01", resource_id="svc:x", stage="S1", week_code="2026-W51"
        )


def test_explicit_manifest_role_overrides_jsonl_default(tmp_path: Path) -> None:
    wh = SqliteEvidenceWarehouse(tmp_path / "wh.db")
    wh.migrate()
    vault = LocalEvidenceVault(tmp_path / "evidence")
    line = json.dumps({"suite_name": "coding", "stage_name": "warm", "ok_count": 10}).encode("utf-8") + b"\n"
    archive = _archive_with_manifest(
        tmp_path / "jsonl_role.tar.gz",
        [("rounds/arm_a/r1/custom.jsonl", "perf_source", line, {"arm_code": "arm_a", "round_code": "r1", "round_scope": "perf_only"})],
    )
    res = WarehouseBundleIngestor(wh, vault).ingest_archive(archive, work_dir=tmp_path / "w", batch_id="b-jsonl")
    assert res["ok"] is True
    uid = round_uid("EXP-2026W51-011", "arm_a", "r1")
    roles = {row["artifact_role"] for row in wh.list_round_artifacts(uid) if row["member_path"].endswith("custom.jsonl")}
    assert roles == {"perf_source"}
