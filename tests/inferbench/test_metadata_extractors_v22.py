"""Unit tests for v2.2 runtime/version/host metadata extractors and enrichment."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest

from inferbench.adapters.analysis.metadata_extractors import (
    extract_host_baseline_text,
    extract_models_info,
    extract_prometheus_meta_text,
    extract_sglang_server_info,
    is_sglang_server_info,
)
from inferbench.adapters.analysis.warehouse_bundle import WarehouseBundleIngestor
from inferbench.adapters.ledger.publication_bridge import _arm_spec
from inferbench.adapters.storage.evidence_vault import LocalEvidenceVault
from inferbench.adapters.storage.warehouse_sqlite import RoundConflict, SqliteEvidenceWarehouse


def _tar_files(path: Path, files: dict[str, bytes]) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def test_metadata_extractors_parse_runtime_models_host_and_metrics() -> None:
    sglang_raw = {
        "version": "0.5.18",
        "model_path": "/models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8",
        "served_model_name": "deepseek-v4-flash",
        "tp_size": 4,
        "dp_size": 1,
        "ep_size": 1,
        "pp_size": 1,
        "context_length": 262144,
        "kv_cache_dtype": "fp8_e4m3",
        "chunked_prefill_size": 8192,
        "max_running_requests": 16,
        "mem_fraction_static": 0.85,
        "cuda_graph_max_bs_decode": 16,
        "reasoning_parser": "deepseek-v4",
        "tool_call_parser": "deepseekv4",
        "speculative_algorithm": "DSPARK",
        "speculative_num_draft_tokens": 3,
        "speculative_dspark_block_size": 2,
        "moe_a2a_backend": "none",
        "host": "40.20.126.235",
    }
    assert is_sglang_server_info(sglang_raw) is True
    extracted = extract_sglang_server_info(sglang_raw, "exp011_weekend_r5/preflight/server_info_arm_e_HG-235.json")
    assert extracted["stack"]["engine_version"] == "0.5.18"
    assert extracted["config"]["tp_size"] == 4
    assert extracted["config"]["speculative_block_size"] == 2
    assert extracted["config"]["cuda_graph_max_bs"] == 16
    assert extracted["hw_observation"]["server_code"] == "HG-235"
    assert "40.20.126.235" not in json.dumps(extracted)

    models = extract_models_info(
        {"data": [{"id": "qwen4-35b", "owned_by": "vllm", "root": "/models_local/Qwen4-35B", "max_model_len": 262144}]},
        "exp011_weekend_r5/preflight/models_arm_d_HG-233.json",
    )
    assert models["stack"]["engine_name"] == "vllm"
    assert models["config"]["context_length"] == 262144
    assert models["hw_observation"]["server_code"] == "HG-233"

    host_ok = extract_host_baseline_text(
        "=== HG-233 ===\nMem: 1542568 99086\nHCU[0]: ok\nHCU[1]: ok\nHCU[7]: ok\n",
        "host_baseline_arm_a_HG-233.txt",
    )
    assert host_ok["hw_observation"] == {"server_code": "HG-233", "ram_gb": 1506.4, "card_count": 3}

    host_denied = extract_host_baseline_text(
        "=== HG-230 ===\ntest001@40.20.126.230: Permission denied (publickey,password).\n",
        "host_baseline_arm_b_HG-230.txt",
    )
    assert host_denied == {"hw_observation": {"server_code": "HG-230"}}
    assert "40.20.126.230" not in json.dumps(host_denied)

    prom = extract_prometheus_meta_text(
        'python_info{implementation="CPython",version="3.10.12"} 1.0\n'
        'vllm:cache_config_info{cache_dtype="auto",gpu_memory_utilization="0.95"} 1.0\n'
        'vllm:spec_decode_num_drafts_total{engine="0"} 100.0\n'
        'vllm:spec_decode_num_draft_tokens_total{engine="0"} 300.0\n'
        'vllm:spec_decode_num_accepted_tokens_total{engine="0"} 180.0\n',
        "arm_d/metrics_post_HG-233.txt",
    )
    assert prom["stack"]["python_version"] == "3.10.12"
    assert prom["config"] == {"kv_cache_dtype": "auto", "mem_fraction_static": 0.95}
    assert prom["spec_decode_counters_json"]["accept_rate"] == 0.6


def test_bundle_ingestion_enriches_existing_round_without_ip_leak(tmp_path: Path) -> None:
    wh = SqliteEvidenceWarehouse(tmp_path / "wh.db")
    wh.migrate()
    vault = LocalEvidenceVault(tmp_path / "evidence")
    perf_bytes = json.dumps(
        {
            "schema": "cluster-perf-bench.raw.v1",
            "server_code": "HG-235",
            "vendor": "hygon",
            "gpu_model": "BW1100",
            "engine": "sglang",
            "model": "deepseek-v4-flash",
            "stages": [{"stage_name": "s1", "concurrency": 1, "ok_count": 8, "total_count": 8, "wall_sec": 2.0, "agg_output_tps": 10.0}],
        }
    ).encode("utf-8")
    t1 = _tar_files(
        tmp_path / "b1.tar.gz",
        {"exp011_weekend_r5/arm_e/perf_HG-235_short_1k.json": perf_bytes},
    )
    r1 = WarehouseBundleIngestor(wh, vault, importer_version="v1").ingest_archive(
        t1, work_dir=tmp_path / "w1", batch_id="b1", campaign_id="EXP-1", week_code="2026-W51"
    )
    assert r1["ok"] is True
    ruid = r1["rounds"][0]["round_uid"]

    sglang_bytes = json.dumps(
        {
            "version": "0.5.18",
            "model_path": "/models_local/DS-V4",
            "served_model_name": "deepseek-v4-flash",
            "tp_size": 4,
            "dp_size": 1,
            "ep_size": 1,
            "pp_size": 1,
            "context_length": 262144,
            "kv_cache_dtype": "fp8_e4m3",
            "speculative_algorithm": "DSPARK",
            "speculative_dspark_block_size": 2,
            "host_ip": "40.20.126.235",
        }
    ).encode("utf-8")
    host_bytes = b"=== HG-235 ===\nMem: 1542568 1000\n" + b"".join(f"HCU[{i}]: 0\n".encode() for i in range(8))
    t2 = _tar_files(
        tmp_path / "b2.tar.gz",
        {
            "exp011_weekend_r5/arm_e/perf_HG-235_short_1k.json": perf_bytes,
            "exp011_weekend_r5/preflight/server_info_arm_e_HG-235.json": sglang_bytes,
            "exp011_weekend_r5/preflight/host_baseline_arm_e_HG-235.txt": host_bytes,
        },
    )

    # Without allow_metadata_enrichment, round conflict is still raised.
    fail = WarehouseBundleIngestor(wh, vault, importer_version="v2.2").ingest_archive(
        t2, work_dir=tmp_path / "w2", batch_id="b2-fail", campaign_id="EXP-1", week_code="2026-W51"
    )
    assert fail["ok"] is False and fail["errors"][0]["code"] == "ROUND_CONFLICT"

    # With allow_metadata_enrichment=True, round metadata is monotonically enriched.
    ok = WarehouseBundleIngestor(wh, vault, importer_version="v2.2").ingest_archive(
        t2,
        work_dir=tmp_path / "w3",
        batch_id="b2-ok",
        campaign_id="EXP-1",
        week_code="2026-W51",
        allow_metadata_enrichment=True,
    )
    assert ok["ok"] is True
    assert ok["rounds"][0]["disposition"] == "METADATA_ENRICHED"
    desc = wh.describe_round(ruid)
    assert desc is not None
    assert desc["engine_version"] == "0.5.18"
    assert desc["tp_size"] == 4 and desc["dp_size"] == 1 and desc["ep_size"] == 1
    assert desc["speculative_algorithm"] == "DSPARK" and desc["speculative_block_size"] == 2
    assert desc["server_code"] == "HG-235" and desc["observed_model"] == "BW1100" and desc["card_count"] == 8
    spec = _arm_spec({"arm_code": "arm_e", "rounds": [{"round_uid": ruid}]}, wh)
    assert spec["engine"] == "sglang 0.5.18"
    assert spec["topology"] == "TP4/DP1/EP1/PP1 + DSPARK(b=2)"
    assert spec["server_code"] == "HG-235"

    # Direct ingest_round with default flag still fails closed.
    with pytest.raises(RoundConflict):
        wh.ingest_round(
            {
                "campaign_id": "EXP-1",
                "week_code": "2026-W51",
                "arm_code": "arm_e",
                "round_code": "r5",
                "round_scope": "perf_only",
                "stack": {"engine_name": "sglang", "engine_version": "9.9.9", "source_artifact_sha256": "a" * 64},
                "config": {"source_artifact_sha256": "a" * 64},
                "source_artifact_sha256": "a" * 64,
                "source_member_path": "__round_context__.json",
                "batch_id": "b2-ok",
                "importer_version": "v2.3",
            },
            [{"sha256": "a" * 64, "storage_key": "k", "byte_size": 1, "media_type": "application/json", "redaction_policy_version": "v1", "created_at": "2026-12-21T00:00:00Z", "member_path": "m", "artifact_role": "perf_source"}],
        )
