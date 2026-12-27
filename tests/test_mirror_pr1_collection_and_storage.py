"""PR-1 unit tests: U-01 engine_prom collection, telemetry storage, 008 migration & zombie recovery."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from inferbench.adapters.collectors.engine_prom import (
    aggregate_engine_metrics,
    parse_prometheus_text,
)
from inferbench.adapters.collectors.telemetry_assembly import build_telemetry_sample
from inferbench.adapters.storage.mirror_sqlite_repo import SqliteMirrorRepo
from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.adapters.storage.telemetry_sqlite import SqliteTelemetryStore
from inferbench.domain.models import CardTelemetry, Vendor


SGLANG_PROM = """
sglang:prompt_tokens_total{model="demo"} 12000
sglang:generation_tokens_total{model="demo"} 4500
sglang:cached_tokens_total{model="demo"} 6000
sglang:time_to_first_token_seconds_sum 12.5
sglang:time_to_first_token_seconds_count 10
sglang:inter_token_latency_seconds_sum 0.8
sglang:inter_token_latency_seconds_count 40
sglang:spec_draft_tokens_total 1000
sglang:spec_accepted_tokens_total 750
sglang:kv_cache_usage_perc 0.42
sglang:num_running_reqs 4
"""

VLLM_PROM = """
vllm:prompt_tokens_total 8000
vllm:generation_tokens_total 3000
vllm:time_to_first_token_seconds_sum 5.0
vllm:time_to_first_token_seconds_count 5
vllm:time_per_output_token_seconds_sum 0.6
vllm:time_per_output_token_seconds_count 30
vllm:spec_decode_num_draft_tokens_total 500
vllm:spec_decode_num_accepted_tokens_total 350
vllm:gpu_cache_usage_perc 0.65
vllm:num_requests_running 2
"""


def test_u01_parse_sglang_and_vllm_tokens_spec_and_latency_pairs() -> None:
    sg = parse_prometheus_text(SGLANG_PROM)
    assert sg.prompt_tokens_total == 12000
    assert sg.generation_tokens_total == 4500
    assert sg.spec_draft_tokens_total == 1000
    assert sg.spec_accepted_tokens_total == 750
    assert sg.ttft_sum_s == pytest.approx(12.5)
    assert sg.ttft_count == 10
    assert sg.tpot_sum_s == pytest.approx(0.8)
    assert sg.tpot_count == 40

    vl = parse_prometheus_text(VLLM_PROM)
    assert vl.prompt_tokens_total == 8000
    assert vl.generation_tokens_total == 3000
    assert vl.spec_draft_tokens_total == 500
    assert vl.spec_accepted_tokens_total == 350
    assert vl.ttft_sum_s == pytest.approx(5.0)
    assert vl.ttft_count == 5
    assert vl.tpot_sum_s == pytest.approx(0.6)
    assert vl.tpot_count == 30


def test_u01_aggregate_preserves_per_endpoint_and_telemetry_store_roundtrip(tmp_path: Path) -> None:
    url_a = "metrics://endpoint-a:30001/metrics"
    url_b = "metrics://endpoint-b:30002/metrics"

    def _fake_fetch(url: str, **kwargs):
        return parse_prometheus_text(SGLANG_PROM if url == url_a else VLLM_PROM)

    with patch("inferbench.adapters.collectors.engine_prom.fetch_engine_metrics", side_effect=_fake_fetch):
        agg = aggregate_engine_metrics((url_a, url_b))
        assert agg.generation_tokens_total == 7500
        assert agg.spec_draft_tokens_total == 1500
        assert agg.spec_accepted_tokens_total == 1100
        assert agg.per_endpoint is not None
        assert set(agg.per_endpoint.keys()) == {url_a, url_b}
        assert agg.per_endpoint[url_a].generation_tokens_total == 4500
        assert agg.per_endpoint[url_b].generation_tokens_total == 3000

        sample = build_telemetry_sample(
            node_id="node-01",
            vendor=Vendor.HYGON,
            cards=(CardTelemetry(card_index=0, hbm_used_gib=40.0, hbm_total_gib=64.0, hbm_pct=62.5),),
            hw_health_ok=True,
            status="ok",
            error="",
            metrics_urls=(url_a, url_b),
            ts_ns=1_700_000_000_000_000_000,
        )
        assert sample.engine_generation_tokens_total == 7500
        assert len(sample.per_instance) == 2
        assert {p["metrics_url"] for p in sample.per_instance} == {url_a, url_b}

    store = SqliteTelemetryStore(tmp_path / "telemetry.db")
    store.insert_node_samples([(sample, {"node_id": "node-01"})])
    res = store.query_node_telemetry(
        "node-01",
        since_ts_ns=1_699_999_000_000_000_000,
        until_ts_ns=1_700_001_000_000_000_000,
        granularity="raw",
    )
    assert res["count"] == 1
    row = res["samples"][0]
    assert row["engine_generation_tokens_total"] == 7500
    assert len(row["per_instance"]) == 2


def test_migration_008_single_active_index_and_zombie_recovery(tmp_path: Path) -> None:
    db_path = tmp_path / "control.db"
    exp_repo = SqliteExperimentRepo(db_path)
    mirror_repo = SqliteMirrorRepo(db_path, write_lock=exp_repo.write_lock)

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat(timespec="seconds")

    # Insert two batches; activating second must switch cleanly, and direct double-active fails
    with mirror_repo._connect() as conn:
        mirror_repo.insert_batch(
            conn,
            {"batch_id": "b1", "archive_sha256": "sha1", "imported_at": now_iso},
            activate=True,
        )
        mirror_repo.insert_batch(
            conn,
            {"batch_id": "b2", "archive_sha256": "sha2", "imported_at": now_iso},
            activate=False,
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE mirror_batches SET is_active = 1 WHERE batch_id = 'b2'")

    switched = mirror_repo.activate_batch("b2")
    assert switched["is_active"] is True
    assert mirror_repo.get_batch("b1")["is_active"] is False

    # Verify default card_ownership = 'node_fallback' and sort whitelist validation
    with mirror_repo._connect() as conn:
        conn.execute(
            "INSERT INTO mirror_instance_metrics_summary (batch_id, service_id, instance_id, node_id, role) "
            "VALUES ('b2', 'svc-1', 'inst-1', 'node-1', 'decode')"
        )
    page = mirror_repo.query_instance_metrics("b2", page=1, page_size=50, sort="hbm_pct_peak:desc")
    assert page["total"] == 1
    assert page["items"][0]["card_ownership"] == "node_fallback"

    with pytest.raises(ValueError):
        mirror_repo.query_instance_metrics("b2", page_size=201)
    with pytest.raises(ValueError):
        mirror_repo.query_instance_metrics("b2", sort="invalid_col:desc")

    # Startup zombie recovery: control_exports 'running' + mirror_import_stages 'committing' + orphan file
    exp_repo.upsert_export("exp-zombie", {"export_id": "exp-zombie", "status": "running"}, updated_at=now_iso)
    staging_dir = tmp_path / ".staging"
    staging_dir.mkdir()
    valid_file = staging_dir / "tok-valid.tar.gz"
    expired_file = staging_dir / "tok-expired.tar.gz"
    orphan_file = staging_dir / "tok-orphan.tar.gz"
    for f in (valid_file, expired_file, orphan_file):
        f.write_bytes(b"stub")

    mirror_repo.create_stage(
        staged_token="tok-valid",
        archive_sha256="s1",
        filename="a.tar.gz",
        file_path=str(valid_file),
        size_bytes=4,
        expires_at=(now + timedelta(minutes=20)).isoformat(timespec="seconds"),
    )
    mirror_repo.update_stage_status("tok-valid", status="committing")

    mirror_repo.create_stage(
        staged_token="tok-expired",
        archive_sha256="s2",
        filename="b.tar.gz",
        file_path=str(expired_file),
        size_bytes=4,
        expires_at=(now - timedelta(minutes=5)).isoformat(timespec="seconds"),
    )
    mirror_repo.update_stage_status("tok-expired", status="committing")

    stats = mirror_repo.recover_zombie_tasks(staging_dir=staging_dir, now_iso=now_iso)
    assert stats["reconciled_exports"] == 1
    assert stats["reverted_stages"] == 1
    assert stats["expired_stages"] == 1
    assert stats["reaped_files"] == 2

    exp_rec = exp_repo.get_export("exp-zombie")
    assert exp_rec["status"] == "failed"
    assert exp_rec["error_code"] == "SERVER_RESTARTED"
    assert mirror_repo.get_stage("tok-valid")["status"] == "staged"
    assert valid_file.exists()
    assert mirror_repo.get_stage("tok-expired")["status"] == "expired"
    assert not expired_file.exists()
    assert not orphan_file.exists()
