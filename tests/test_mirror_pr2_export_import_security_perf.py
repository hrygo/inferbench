"""PR-2 Acceptance Tests: U-02~U-05, S-01~S-05, P-01 (Export, Import, Security, Perf)."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import tarfile
import time
import tracemalloc
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from inferbench import MIRROR_SCHEMA_VERSION
from inferbench.adapters.analysis.bundle_ingestor import BundleIngestor
from inferbench.adapters.analysis.warehouse_bundle import WarehouseBundleIngestor
from inferbench.adapters.export.cluster_metrics_mirror import (
    classify_point_card_ownership,
    compute_counter_delta_and_rate,
    compute_spec_accept_rate,
    compute_window_latency_ms,
    degrade_window_ownership,
    downsample_instance_series,
    materialize_instance_metrics_stream,
    query_series_from_wide_gz,
)
from inferbench.adapters.export.mirror_exporter import MirrorExporter
from inferbench.adapters.export.mirror_importer import MirrorImporter
from inferbench.adapters.storage.evidence_vault import LocalEvidenceVault
from inferbench.adapters.storage.mirror_stage_repo import SqliteMirrorStageRepo
from inferbench.adapters.storage.offline_snapshot_store import SqliteOfflineSnapshotStore
from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.adapters.storage.telemetry_sqlite import SqliteTelemetryStore
from inferbench.adapters.storage.warehouse_sqlite import SqliteEvidenceWarehouse
from inferbench.domain.models import (
    CardTelemetry,
    Experiment,
    ExperimentPlan,
    ExperimentStatus,
    LoadGenEngine,
    LoadMode,
    Node,
    Run,
    StageSpec,
    TelemetrySample,
    Vendor,
)
from inferbench.ports.export import (
    MirrorArchiveTooLargeError,
    MirrorExportScope,
    MirrorStageBusyError,
    MirrorValidationError,
    SecretLeakBlockedError,
)


def _iter_file_chunks(path: Path, chunk_size: int = 256 * 1024):
    with path.open("rb") as fh:
        while True:
            buf = fh.read(chunk_size)
            if not buf:
                break
            yield buf


def _seed_online_env(tmp_path: Path, *, telemetry_rows: int = 12, include_secret: bool = False):
    db_path = tmp_path / "online.db"
    telemetry_db_path = tmp_path / "online_telemetry.db"
    artifacts_dir = tmp_path / "online_artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    repo = SqliteExperimentRepo(db_path)
    mirror_repo = SqliteMirrorStageRepo(db_path, write_lock=repo.write_lock)
    telemetry_store = SqliteTelemetryStore(telemetry_db_path)

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat(timespec="seconds")

    repo.upsert_node(
        Node(
            node_id="node-alpha",
            hostname="node-alpha",
            host_ip="10.0.0.1",
            vendor=Vendor.HYGON,
            card_count=4,
            last_seen_at=now_iso,
        )
    )
    exp = Experiment(
        experiment_id="exp-001",
        name="Prefill Decode Baseline",
        description="Check throughput",
        status=ExperimentStatus.COMPLETED,
        created_at=now_iso,
    )
    plan = ExperimentPlan(
        plan_id="plan-001",
        experiment_id="exp-001",
        plan_version=1,
        stages=(StageSpec(seq_no=1, stage_name="c4", node_id="node-alpha", profile="short_bench"),),
        estimated_duration_sec=60,
        checksum_sha256="a" * 64,
        created_at=now_iso,
    )
    repo.create_experiment(exp, plan)

    run_art_dir = artifacts_dir / "runs" / "run-001"
    run_art_dir.mkdir(parents=True, exist_ok=True)
    perf_payload = {
        "suite_name": "short_bench",
        "stages": [
            {
                "stage_name": "c4",
                "concurrency": 4,
                "ok_count": 20,
                "total_count": 20,
                "error_count": 0,
                "ttft_p50_ms": 110.5,
                "tpot_p50_ms": 18.2,
                "wall_tps": 240.0,
            }
        ],
    }
    if include_secret:
        perf_payload["notes"] = "Authorization: Bearer sk-1234567890abcdef1234567890abcdef"
    (run_art_dir / "perf_short.json").write_text(json.dumps(perf_payload), encoding="utf-8")

    run = Run(
        run_id="run-001",
        experiment_id="exp-001",
        plan_id="plan-001",
        idempotency_key="idem-001",
        load_mode=LoadMode.REMOTE,
        engine=LoadGenEngine.HTTPX,
        status=ExperimentStatus.COMPLETED,
        artifact_dir=str(run_art_dir),
        summary={"wall_tps": 240.0},
        started_at=now_iso,
        ended_at=now_iso,
    )
    repo.create_run(run)

    base_ns = int((now - timedelta(seconds=telemetry_rows * 10 + 60)).timestamp() * 1_000_000_000)
    samples: list[TelemetrySample] = []
    for i in range(telemetry_rows):
        ts_ns = base_ns + i * 10_000_000_000
        samples.append(
            TelemetrySample(
                ts_ns=ts_ns,
                node_id="node-alpha",
                vendor=Vendor.HYGON,
                hbm_used_gib=32.0 + (i % 5),
                hbm_total_gib=64.0,
                hbm_peak_pct=52.0,
                card_util_avg_pct=50.0 + (i % 20),
                card_temp_max_c=61.0,
                card_power_total_w=415.0,
                engine_running_requests=4,
                engine_queue_depth=1,
                engine_kv_cache_usage_pct=38.5,
                engine_prompt_tokens_total=1000 + i * 500,
                engine_generation_tokens_total=500 + i * 250,
                cards=(
                    CardTelemetry(card_index=0, hbm_used_gib=16.0, hbm_total_gib=32.0, hbm_pct=50.0, util_pct=55.0, temp_c=61.0, power_w=210.0),
                    CardTelemetry(card_index=1, hbm_used_gib=16.0, hbm_total_gib=32.0, hbm_pct=50.0, util_pct=53.0, temp_c=60.0, power_w=205.0),
                ),
                per_instance=(
                    {
                        "metrics_url": "metrics://node-alpha:30001/metrics",
                        "running_requests": 4,
                        "queue_depth": 1,
                        "kv_cache_usage_pct": 38.5,
                        "prompt_tokens_total": 1000 + i * 500,
                        "generation_tokens_total": 500 + i * 250,
                        "spec_draft_tokens_total": 200 + i * 100,
                        "spec_accepted_tokens_total": 150 + i * 75,
                        "ttft_sum_s": 1.0 + i * 0.5,
                        "ttft_count": 10 + i * 5,
                        "tpot_sum_s": 0.5 + i * 0.2,
                        "tpot_count": 20 + i * 10,
                    },
                ),
            )
        )
    telemetry_store.insert_node_samples([(s, {}) for s in samples])

    exporter = MirrorExporter(repo, artifact_root=artifacts_dir, telemetry_db_path=telemetry_db_path)
    return repo, mirror_repo, telemetry_store, exporter, artifacts_dir


def _build_offline_importer(tmp_path: Path, **kwargs):
    tmp_path.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "offline.db"
    artifacts_dir = tmp_path / "offline_artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    repo = SqliteExperimentRepo(db_path)
    stage_repo = SqliteMirrorStageRepo(db_path, write_lock=repo.write_lock)
    store = SqliteOfflineSnapshotStore(catalog_db_path=db_path, state_dir=tmp_path)

    class _BatchCompat:
        def get_stage(self, token):
            return stage_repo.get_stage(token)
        def create_stage(self, **kw):
            return stage_repo.create_stage(**kw)
        def update_stage_status(self, *a, **kw):
            return stage_repo.update_stage_status(*a, **kw)
        def get_active_batch(self):
            return store.get_active_snapshot()

    importer = MirrorImporter(
        repo,
        stage_repo,
        store,
        artifact_root=artifacts_dir,
        **kwargs,
    )
    return repo, _BatchCompat(), importer, artifacts_dir


def test_u02_exporter_header_first_manifest_last_and_redaction(tmp_path: Path) -> None:
    _, _, _, exporter, _ = _seed_online_env(tmp_path, include_secret=True)
    scope_strict = MirrorExportScope(
        include_cluster_state=True,
        include_metrics=True,
        include_experiments=True,
        include_preflight=False,
        metrics_window="24h",
        experiment_ids=("exp-001",),
        auto_redact=False,
        bundle_label="cluster-prod-sim",
    )

    # dry_run preview works without scanning files
    preview = exporter.preview_export(scope_strict)
    assert preview.schema_version == MIRROR_SCHEMA_VERSION
    assert preview.counts["experiments"] == 1
    assert preview.counts["runs"] == 1
    assert preview.estimated_bytes > 0

    # Secret blocked when auto_redact=False (S-05)
    with pytest.raises(SecretLeakBlockedError) as exc_info:
        exporter.export_to_tar(scope_strict, output_dir=tmp_path / "blocked_out")
    assert exc_info.value.hits

    # auto_redact=True succeeds and scrubs secret
    scope_redacted = MirrorExportScope(
        include_cluster_state=True,
        include_metrics=True,
        include_experiments=True,
        include_preflight=False,
        metrics_window="24h",
        experiment_ids=("exp-001",),
        auto_redact=True,
        bundle_label="cluster-prod-sim",
    )
    out_tar, manifest = exporter.export_to_tar(scope_redacted, output_dir=tmp_path / "out")
    assert manifest["schema_version"] == MIRROR_SCHEMA_VERSION
    assert out_tar.is_file()

    with tarfile.open(out_tar, "r:gz") as tar:
        names = [m.name for m in tar.getmembers()]
        assert names[0] == "header.json"
        assert names[-1] == "manifest.json"
        assert not any("handback_compat" in n for n in names)
        header_bytes = tar.extractfile("header.json").read()
        tar_manifest = json.loads(tar.extractfile("manifest.json").read().decode("utf-8"))
        assert tar_manifest["schema_version"] == MIRROR_SCHEMA_VERSION
        assert tar_manifest["header_sha256"] == hashlib.sha256(header_bytes).hexdigest()
        perf_member = [n for n in names if n.endswith("perf_short.json")][0]
        perf_text = tar.extractfile(perf_member).read().decode("utf-8")
        assert "sk-1234567890abcdef" not in perf_text


def test_u03_cluster_metrics_mirror_formulas_and_streaming(tmp_path: Path) -> None:
    # Ownership precedence & degradation
    assert classify_point_card_ownership([0, 1], [[2, 3]]) == "exclusive"
    assert classify_point_card_ownership([0, 1], [[1, 2]]) == "shared"
    assert classify_point_card_ownership([], [[0, 1]]) == "node_fallback"
    assert degrade_window_ownership(["exclusive", "shared"]) == "shared"
    assert degrade_window_ownership(["exclusive", "node_fallback"]) == "node_fallback"

    # Latency window diff
    assert compute_window_latency_ms(1.0, 10, 2.0, 20, dt_sec=10.0) == pytest.approx(100.0)
    assert compute_window_latency_ms(2.0, 20, 1.0, 5, dt_sec=10.0) is None
    assert compute_window_latency_ms(1.0, 10, 2.0, 20, dt_sec=300.0, max_rate_gap_sec=120.0) is None

    # Counter delta & reset handling
    assert compute_counter_delta_and_rate(100, 300, dt_sec=10.0) == (200, 20.0)
    assert compute_counter_delta_and_rate(300, 50, dt_sec=10.0) == (None, None)

    # Spec accept rate
    assert compute_spec_accept_rate(100, 300, 75, 225, dt_sec=10.0) == pytest.approx(0.75)

    # Streaming materialize & series query
    base_ns = int(datetime(2026, 4, 15, 10, 0, 0, tzinfo=timezone.utc).timestamp() * 1_000_000_000)
    service_members = [
        {
            "service_id": "svc-1",
            "service_name": "DeepSeek-V4",
            "instance_id": "inst-1",
            "node_id": "node-alpha",
            "role": "unified",
            "model": "DeepSeek-V4",
            "engine": "sglang",
            "physical_device_indices": [0, 1],
            "metrics_urls": ["metrics://node-alpha:30001/metrics"],
        }
    ]
    rows = [
        {
            "node_id": "node-alpha",
            "ts_ns": base_ns + i * 30_000_000_000,
            "hbm_used_gib": 32.0,
            "hbm_total_gib": 64.0,
            "hbm_peak_pct": 50.0,
            "card_util_avg_pct": 60.0 + (i % 10),
            "engine_kv_cache_usage_pct": 40.0,
            "engine_prompt_tokens_total": 1000 + i * 200,
            "engine_generation_tokens_total": 500 + i * 100,
            "cards": [
                {"card_index": 0, "hbm_used_gib": 16.0, "hbm_total_gib": 32.0, "hbm_pct": 50.0, "util_pct": 62.0, "temp_c": 60.0, "power_w": 200.0},
                {"card_index": 1, "hbm_used_gib": 16.0, "hbm_total_gib": 32.0, "hbm_pct": 50.0, "util_pct": 60.0, "temp_c": 59.0, "power_w": 198.0},
            ],
            "per_instance": [
                {
                    "metrics_url": "metrics://node-alpha:30001/metrics",
                    "prompt_tokens_total": 1000 + i * 200,
                    "generation_tokens_total": 500 + i * 100,
                    "spec_draft_tokens_total": 200 + i * 100,
                    "spec_accepted_tokens_total": 150 + i * 75,
                    "ttft_sum_s": 0.5 + i * 0.2,
                    "ttft_count": 5 + i * 2,
                    "tpot_sum_s": 0.2 + i * 0.1,
                    "tpot_count": 10 + i * 5,
                }
            ],
        }
        for i in range(60)
    ]
    wide_gz = tmp_path / "instance_metrics_wide.jsonl.gz"
    summary_csv = tmp_path / "instance_metrics_summary.csv"
    summaries, wide_count = materialize_instance_metrics_stream(
        iter(rows),
        service_members=service_members,
        wide_gz_path=wide_gz,
        summary_csv_path=summary_csv,
    )
    assert wide_count == 60
    assert len(summaries) == 1
    s = summaries[0]
    assert s["node_id"] == "node-alpha"
    assert s["card_ownership"] == "exclusive"
    assert s["input_tok_s_avg"] > 0
    assert s["output_tok_s_avg"] > 0
    assert s["output_tok_s_per_gpu_avg"] > 0
    assert s["engine_ttft_win_avg_ms"] == pytest.approx(100.0)
    assert s["engine_tpot_win_avg_ms"] == pytest.approx(20.0)
    assert s["spec_accept_rate"] == pytest.approx(0.75)

    series = query_series_from_wide_gz(wide_gz, instance_id="inst-1", node_id="node-alpha", max_points=20)
    assert 1 <= len(series) <= 20
    down = downsample_instance_series([{"ts_ns": base_ns + i * 1_000_000_000, "output_tok_s": float(i)} for i in range(500)], max_points=100)
    assert len(down) <= 100


def test_u04_upload_once_stage_commit_rollback_and_delete(tmp_path: Path) -> None:
    _, _, _, exporter, _ = _seed_online_env(tmp_path, telemetry_rows=10)
    out_tar, _ = exporter.export_to_tar(
        MirrorExportScope(
            include_cluster_state=True,
            include_metrics=True,
            include_experiments=True,
            metrics_window="24h",
            experiment_ids=("exp-001",),
            bundle_label="cluster-prod-sim",
        ),
        output_dir=tmp_path / "exports",
    )

    repo, mirror_repo, importer, _ = _build_offline_importer(tmp_path / "offline")

    # 1. Stage once
    staged = importer.stage_stream(_iter_file_chunks(out_tar), filename="mirror.tar.gz")
    assert staged.staged_token
    assert staged.already_imported is False
    assert staged.archive_sha256 == hashlib.sha256(out_tar.read_bytes()).hexdigest()

    # 2. Inspect archive
    inspected = importer.inspect_archive(out_tar)
    assert inspected.header["schema_version"] == MIRROR_SCHEMA_VERSION

    # 3. Simulated DB failure during commit rolls back to 'staged' and preserves staged file
    with pytest.raises(RuntimeError, match="simulated crash"):
        importer.commit_staged(
            staged.staged_token,
            conflict_policy="skip",
            _inject_db_error=RuntimeError("simulated crash"),
        )
    row_after_fail = mirror_repo.get_stage(staged.staged_token)
    assert row_after_fail is not None
    assert row_after_fail["status"] == "staged"
    assert Path(row_after_fail["file_path"]).is_file()

    # 4. Retry commit cleanly
    committed = importer.commit_staged(staged.staged_token, conflict_policy="skip")
    assert committed.batch_id
    assert committed.counts["imported_experiments"] == 1
    assert committed.counts["imported_runs"] == 1
    assert committed.counts["instance_metrics_rows"] == 1
    assert repo.get_experiment("exp-001") is not None
    active = mirror_repo.get_active_batch()
    assert active is not None and active["batch_id"] == committed.batch_id
    assert Path(active["artifact_dir"]).is_dir()

    # 5. Idempotent re-commit returns cached result within 24h
    committed_again = importer.commit_staged(staged.staged_token, conflict_policy="skip")
    assert committed_again.batch_id == committed.batch_id

    # 6. Duplicate upload after commit short-circuits with already_imported=True
    staged_after_commit = importer.stage_stream(_iter_file_chunks(out_tar), filename="mirror.tar.gz")
    assert staged_after_commit.already_imported is True
    assert staged_after_commit.duplicate_of_batch_id == committed.batch_id

    # 7. Delete committed stage is idempotent and preserves result_json
    importer.delete_stage(staged.staged_token)
    row_after_del = mirror_repo.get_stage(staged.staged_token)
    assert row_after_del is not None
    assert row_after_del["status"] == "committed"
    assert row_after_del["result"]

    # 8. Delete while committing raises MirrorStageBusyError (409)
    mirror_repo.create_stage(
        staged_token="tok-busy",
        archive_sha256="abc",
        filename="busy.tar.gz",
        file_path=str(tmp_path / "busy.tar.gz"),
        size_bytes=10,
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(timespec="seconds"),
    )
    mirror_repo.update_stage_status("tok-busy", status="committing")
    with pytest.raises(MirrorStageBusyError):
        importer.delete_stage("tok-busy")


def test_u05_warehouse_three_tier_whitelist(tmp_path: Path) -> None:
    _, _, _, exporter, _ = _seed_online_env(tmp_path, telemetry_rows=5)
    out_tar, _ = exporter.export_to_tar(
        MirrorExportScope(
            include_cluster_state=True,
            include_metrics=True,
            include_experiments=True,
            metrics_window="24h",
            experiment_ids=("exp-001",),
            bundle_label="cluster-sim",
        ),
        output_dir=tmp_path / "wh_exports",
    )

    ingested = BundleIngestor().ingest(out_tar, work_dir=tmp_path / "extract")
    assert ingested.format_kind == MIRROR_SCHEMA_VERSION
    assert len(ingested.experiments) == 1
    assert len(ingested.runs) == 1

    wh = SqliteEvidenceWarehouse(tmp_path / "warehouse.db")
    wh.migrate()
    vault = LocalEvidenceVault(tmp_path / "vault")
    wh_ingestor = WarehouseBundleIngestor(wh, vault)
    result = wh_ingestor.ingest_archive(
        out_tar,
        work_dir=tmp_path / "wh_work",
        batch_id="wh-batch-1",
    )
    assert result["ok"] is True
    assert result["disposition"] != "QUARANTINED"
    assert result["blocked"] == []
    assert result["round_count"] == 1


def _make_custom_tar(path: Path, entries: list[tuple[str, bytes | str, str]]) -> Path:
    with tarfile.open(path, "w:gz", compresslevel=3) as tar:
        for name, data, kind in entries:
            info = tarfile.TarInfo(name=name)
            if kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = str(data)
                tar.addfile(info)
            elif kind == "hardlink":
                info.type = tarfile.LNKTYPE
                info.linkname = str(data)
                tar.addfile(info)
            else:
                raw = data.encode("utf-8") if isinstance(data, str) else data
                info.size = len(raw)
                tar.addfile(info, io.BytesIO(raw))
    return path


def test_s01_to_s04_security_hardening(tmp_path: Path) -> None:
    # S-01: Exceeds compressed byte limit -> 413 MirrorArchiveTooLargeError
    _, _, importer_small, _ = _build_offline_importer(tmp_path / "s1", max_compressed_bytes=512)
    with pytest.raises(MirrorArchiveTooLargeError):
        importer_small.stage_stream([b"A" * 2048], filename="too_big.tar.gz")

    _, _, importer, _ = _build_offline_importer(tmp_path / "s2", max_entries=5, max_uncompressed_bytes=1024 * 1024)

    # S-02a: Entry count limit exceeded -> 422
    many_tar = _make_custom_tar(
        tmp_path / "many.tar.gz",
        [(f"f{i}.txt", "x", "file") for i in range(8)],
    )
    with pytest.raises(MirrorValidationError):
        importer.stage_stream(_iter_file_chunks(many_tar), filename="many.tar.gz")

    # S-02b: Decompression ratio bomb (>50x over 1 MiB) -> 422
    _, _, importer_ratio, _ = _build_offline_importer(
        tmp_path / "s2b",
        max_uncompressed_bytes=100 * 1024 * 1024,
        decompression_ratio_threshold=1024 * 1024,
        max_decompression_ratio=50.0,
    )
    header_bytes = json.dumps({"schema_version": MIRROR_SCHEMA_VERSION}).encode("utf-8")
    bomb_tar = _make_custom_tar(
        tmp_path / "bomb.tar.gz",
        [("header.json", header_bytes, "file"), ("zeros.bin", b"\x00" * (2 * 1024 * 1024), "file")],
    )
    with pytest.raises(MirrorValidationError, match="decompression ratio"):
        importer_ratio.stage_stream(_iter_file_chunks(bomb_tar), filename="bomb.tar.gz")

    # S-03a: Path traversal -> 422
    trav_tar = _make_custom_tar(tmp_path / "trav.tar.gz", [("../evil.txt", "bad", "file")])
    with pytest.raises(MirrorValidationError):
        importer.stage_stream(_iter_file_chunks(trav_tar), filename="trav.tar.gz")

    # S-03b: Symlink -> 422
    sym_tar = _make_custom_tar(tmp_path / "sym.tar.gz", [("link.txt", "/etc/passwd", "symlink")])
    with pytest.raises(MirrorValidationError):
        importer.stage_stream(_iter_file_chunks(sym_tar), filename="sym.tar.gz")

    # S-03c: Duplicate member -> 422
    dup_tar = _make_custom_tar(
        tmp_path / "dup.tar.gz",
        [("header.json", "{}", "file"), ("header.json", "{}", "file")],
    )
    with pytest.raises(MirrorValidationError, match="Duplicate"):
        importer.stage_stream(_iter_file_chunks(dup_tar), filename="dup.tar.gz")

    # S-04: Unregistered file not in manifest.json -> 422
    hdr = json.dumps({"schema_version": MIRROR_SCHEMA_VERSION, "export_id": "E1"}).encode("utf-8")
    man = json.dumps(
        {
            "schema_version": MIRROR_SCHEMA_VERSION,
            "export_id": "E1",
            "header_sha256": hashlib.sha256(hdr).hexdigest(),
            "files": [{"path": "header.json", "size": len(hdr), "sha256": hashlib.sha256(hdr).hexdigest()}],
        }
    ).encode("utf-8")
    unreg_tar = _make_custom_tar(
        tmp_path / "unreg.tar.gz",
        [
            ("header.json", hdr, "file"),
            ("sneaky.json", b"{}", "file"),
            ("manifest.json", man, "file"),
        ],
    )
    with pytest.raises(MirrorValidationError, match="Unregistered"):
        importer.stage_stream(_iter_file_chunks(unreg_tar), filename="unreg.tar.gz")


def test_p01_empirical_benchmarks(tmp_path: Path) -> None:
    # Seed 10,000 raw telemetry rows to verify dry_run latency and streaming memory
    _, _, _, exporter, _ = _seed_online_env(tmp_path, telemetry_rows=10_000)
    scope = MirrorExportScope(
        include_cluster_state=True,
        include_metrics=True,
        include_experiments=True,
        metrics_window="48h",
        experiment_ids=("exp-001",),
        bundle_label="cluster-bench",
    )

    # 1. dry_run latency (must be < 200ms even with 10k rows)
    t0 = time.perf_counter()
    preview = exporter.preview_export(scope)
    dry_run_ms = (time.perf_counter() - t0) * 1000.0
    assert preview.counts["telemetry_raw_rows"] == 10_000
    assert dry_run_ms < 200.0, f"dry_run took {dry_run_ms:.1f}ms (> 200ms)"

    # 2. Streaming export peak memory (< 64 MiB) & compresslevel=3 throughput
    tracemalloc.start()
    t_exp = time.perf_counter()
    tar_lvl3, _ = exporter.export_to_tar(scope, output_dir=tmp_path / "bench_out")
    lvl3_s = time.perf_counter() - t_exp
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert peak_bytes < 64 * 1024 * 1024, f"Peak memory {peak_bytes / (1024 * 1024):.1f} MiB >= 64 MiB"

    # 3. Compare compresslevel=3 vs compresslevel=9 on same archive content
    raw_buf = io.BytesIO()
    with tarfile.open(tar_lvl3, "r:gz") as src:
        with tarfile.open(fileobj=raw_buf, mode="w") as dst:
            for m in src.getmembers():
                f = src.extractfile(m)
                dst.addfile(m, f)
    raw_tar_bytes = raw_buf.getvalue()

    t3 = time.perf_counter()
    c3 = gzip.compress(raw_tar_bytes, compresslevel=3)
    d3 = time.perf_counter() - t3

    t9 = time.perf_counter()
    c9 = gzip.compress(raw_tar_bytes, compresslevel=9)
    d9 = time.perf_counter() - t9

    assert len(c3) > 0 and len(c9) > 0

    # 4. Single-pass stage_stream latency
    _, _, importer, _ = _build_offline_importer(tmp_path / "bench_imp")
    t_stage = time.perf_counter()
    staged = importer.stage_stream(_iter_file_chunks(tar_lvl3), filename="bench_lvl3.tar.gz")
    stage_ms = (time.perf_counter() - t_stage) * 1000.0
    assert staged.staged_token
    assert stage_ms < 5000.0
    print(
        f"\n[P-01] dry_run={dry_run_ms:.1f}ms, export_lvl3={lvl3_s*1000:.1f}ms, "
        f"peak_mem={peak_bytes/(1024*1024):.2f}MiB, gz_lvl3={len(c3)}B({d3*1000:.1f}ms) vs "
        f"gz_lvl9={len(c9)}B({d9*1000:.1f}ms), stage={stage_ms:.1f}ms"
    )


def test_p02_preview_size_accuracy_and_continuous_progress(tmp_path: Path) -> None:
    """Verify dry_run size estimation tracks actual tar.gz size and progress_cb streams smoothly past 35%."""
    _, _, _, exporter, _ = _seed_online_env(tmp_path, telemetry_rows=600)

    # Add a preflight archive (precompressed) so preflight_files counting & size estimation are exercised
    pf_dir = exporter._artifact_root / "_preflight"
    pf_dir.mkdir(parents=True, exist_ok=True)
    pf_blob = os.urandom(64 * 1024)
    (pf_dir / "node-a_raw.tar.gz").write_bytes(pf_blob)

    scope = MirrorExportScope(
        include_cluster_state=True,
        include_metrics=True,
        include_experiments=True,
        include_preflight=True,
        metrics_window="48h",
        experiment_ids=("exp-001",),
        bundle_label="cluster-accuracy",
    )

    preview = exporter.preview_export(scope)
    assert preview.counts["telemetry_raw_rows"] == 600
    assert preview.counts["instance_metric_rows"] > 0
    assert preview.counts["preflight_files"] == 1

    ticks: list[tuple[int, str]] = []
    tar_path, manifest = exporter.export_to_tar(
        scope,
        output_dir=tmp_path / "acc_out",
        progress_cb=lambda pct, label: ticks.append((pct, label)),
    )
    assert manifest["counts"]["experiments"] == 1
    assert manifest["counts"]["runs"] == 1
    assert manifest["counts"]["preflight_files"] == 1
    assert "metrics" in manifest["domains"] and "preflight" in manifest["domains"]

    actual_bytes = tar_path.stat().st_size
    ratio = preview.estimated_bytes / max(1, actual_bytes)
    assert 0.5 <= ratio <= 2.0, (
        f"Preview estimate {preview.estimated_bytes}B diverged from actual {actual_bytes}B (ratio={ratio:.2f})"
    )

    # Verify header.json preflight_files count is accurate (not hardcoded 0)
    with tarfile.open(tar_path, "r:gz") as tf:
        header_member = tf.getmember("header.json")
        header_doc = json.loads(tf.extractfile(header_member).read().decode("utf-8"))
        assert header_doc["counts"]["preflight_files"] == 1

    # Verify monotonic continuous progress without stalling at 35%
    pcts = [p for p, _ in ticks]
    assert pcts and pcts[0] < 10 and pcts[-1] == 100
    assert pcts == sorted(pcts), f"Non-monotonic progress ticks: {pcts}"
    mid_ticks = sorted({p for p in pcts if 35 < p < 95})
    assert len(mid_ticks) >= 3, f"Expected smooth intermediate ticks between 35% and 95%, got {pcts}"

