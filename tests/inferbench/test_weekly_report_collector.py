"""Offline tests for scripts/weekly_report v2 collector, multi-week trends, A/B/N Studies, and HTML5 output."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))

from weekly_report import FACTS_SCHEMA_VERSION, PUBLICATION_CONTRACT_VERSION  # noqa: E402
from weekly_report.archive_parser import parse_mirror_archives  # noqa: E402
from weekly_report.collect_facts import compute_wow_delta  # noqa: E402
from weekly_report.collect_facts import main as collect_main  # noqa: E402
from weekly_report.html_renderer import render_html_report  # noqa: E402
from weekly_report.humanize import (  # noqa: E402
    humanize_campaign_name,
    humanize_cli_params,
    humanize_error_code,
    humanize_error_layer,
    humanize_pr_title,
    humanize_risk_flag,
    humanize_scenario,
    humanize_suite,
    humanize_vendor,
    humanize_verdict,
    humanize_waiver,
)
from weekly_report.redaction import (  # noqa: E402
    find_local_paths,
    redact_text,
    resolve_week_window,
    scan_for_leaks,
)
from weekly_report.sources import (  # noqa: E402
    classify_change,
    collect_local_control,
    extract_week_trend_point,
    load_history_facts,
    parse_publication_v2,
    summarize_github_activity,
)


def _iso_to_ns(iso_str: str) -> int:
    dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    return int(dt.astimezone(timezone.utc).timestamp() * 1_000_000_000)


def _json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _gz_jsonl_bytes(rows: list[dict[str, Any]]) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        for row in rows:
            gz.write((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))
    return buf.getvalue()


def _build_mirror_v2_tar(
    path: Path,
    entries: dict[str, bytes],
    *,
    corrupt_header_sha: bool = False,
    corrupt_file_sha: str | None = None,
) -> Path:
    header = {
        "schema_version": "inferbench.mirror.v2",
        "export_id": "mirror_test_001",
        "bundle_label": "weekly-test",
        "profile": "standard",
        "domains": ["cluster_state", "metrics", "experiments", "studies"],
        "generated_at": "2026-12-25T10:00:00Z",
    }
    header_bytes = _json_bytes(header)
    header_sha = hashlib.sha256(header_bytes).hexdigest()
    manifest_files: list[dict[str, Any]] = []
    total_uncompressed = len(header_bytes)

    with tarfile.open(path, "w:gz") as tf:
        hinfo = tarfile.TarInfo(name="header.json")
        hinfo.size = len(header_bytes)
        tf.addfile(hinfo, io.BytesIO(header_bytes))

        for name, data in entries.items():
            digest = hashlib.sha256(data).hexdigest()
            if corrupt_file_sha == name:
                digest = "0" * 64
            manifest_files.append({"path": name, "size": len(data), "sha256": digest})
            total_uncompressed += len(data)
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

        manifest = {
            "schema_version": "inferbench.mirror.v2",
            "export_id": "mirror_test_001",
            "generated_at": "2026-12-25T10:00:00Z",
            "header_sha256": ("f" * 64) if corrupt_header_sha else header_sha,
            "domains": header["domains"],
            "total_uncompressed_bytes": total_uncompressed,
            "files": manifest_files,
        }
        mbytes = _json_bytes(manifest)
        minfo = tarfile.TarInfo(name="manifest.json")
        minfo.size = len(mbytes)
        tf.addfile(minfo, io.BytesIO(mbytes))
    return path


def _sample_mirror_entries() -> dict[str, bytes]:
    ts_in_week_ns = _iso_to_ns("2026-12-23T06:00:00Z")
    ts_out_week_ns = _iso_to_ns("2026-12-10T06:00:00Z")
    summary_csv = (
        "service_id,service_name,instance_id,node_id,role,model,engine,card_count,card_ownership,"
        "window_start_ns,window_end_ns,prompt_tokens_total,generation_tokens_total,cached_tokens_total,"
        "total_tokens_total,input_tok_s_avg,input_tok_s_peak,output_tok_s_avg,output_tok_s_peak,"
        "output_tok_s_per_gpu_avg,goodput_tok_s_per_gpu_avg,spec_accept_rate,hbm_used_gib_peak,"
        "hbm_pct_avg,hbm_pct_peak,kv_cache_pct_peak,ttft_p50_ms,ttft_p95_ms,tpot_p95_ms,"
        "engine_ttft_win_avg_ms,engine_tpot_win_avg_ms,engine_prefill_time_avg_ms,engine_decode_time_avg_ms,"
        "retracted_delta\n"
        f"svc-1,Main,inst-1,node-a,unified,model-alpha,sglang,4,exclusive,{ts_in_week_ns},{ts_in_week_ns + 60},"
        "10000,5000,4000,15000,200,300,100,140,180.5,150.25,0.72,420.0,80.0,88.0,75.0,90,180,22,85,20,40,15,\n"
        f"svc-2,Shared,inst-2,node-a,unified,model-beta,vllm,4,shared,{ts_in_week_ns},{ts_in_week_ns + 60},"
        "2000,1000,500,3000,50,60,30,40,999.0,999.0,,300.0,70.0,72.0,60.0,100,200,30,90,25,50,18,2\n"
    ).encode("utf-8")
    return {
        "cluster_state/nodes.json": _json_bytes(
            [
                {
                    "node_id": "node-a",
                    "vendor": "hygon",
                    "arch": "x86_64",
                    "status": "online",
                    "card_count": 8,
                    "agent_version": "2.0.0",
                    "capabilities_json": json.dumps({"card_model": "BW1100", "hbm_per_card_gib": 128.0}),
                },
                {
                    "node_id": "node-b",
                    "vendor": "ascend",
                    "arch": "aarch64",
                    "status": "offline",
                    "card_count": 8,
                    "agent_version": "1.9.4",
                    "capabilities_json": json.dumps({"card_model": "910B3", "hbm_per_card_gib": 64.0}),
                },
            ]
        ),
        "cluster_state/services.json": _json_bytes(
            [{"service_id": "svc-1", "models": ["model-alpha"], "architecture": "tp4"}]
        ),
        "cluster_state/topology_changes.json": _json_bytes(
            [
                {"event_id": "tc1", "ts": "2026-12-23T05:00:00Z", "node_id": "node-a"},
                {"event_id": "tc_old", "ts": "2026-12-01T05:00:00Z", "node_id": "node-a"},
            ]
        ),
        "metrics/instance_metrics_summary.csv": summary_csv,
        "metrics/node_telemetry_rollup.jsonl.gz": _gz_jsonl_bytes(
            [
                {
                    "granularity": "15m",
                    "node_id": "node-a",
                    "bucket_ts_ns": ts_in_week_ns,
                    "hbm_peak_pct_avg": 78.0,
                    "hbm_peak_pct_max": 89.5,
                    "card_util_avg_pct_avg": 65.0,
                    "card_util_avg_pct_max": 92.0,
                    "engine_kv_cache_usage_pct_avg": 55.0,
                    "engine_kv_cache_usage_pct_max": 81.0,
                    "engine_cache_hit_rate_avg": 0.68,
                    "engine_output_tok_s_avg": 420.0,
                    "engine_queue_depth_max": 7,
                    "engine_retracted_delta": 3,
                    "error_samples": 1,
                },
                {
                    "granularity": "1m",
                    "node_id": "node-a",
                    "bucket_ts_ns": ts_in_week_ns,
                    "hbm_peak_pct_avg": 11.0,
                    "engine_retracted_delta": 999,
                },
                {
                    "granularity": "15m",
                    "node_id": "node-a",
                    "bucket_ts_ns": ts_out_week_ns,
                    "hbm_peak_pct_avg": 99.0,
                    "engine_retracted_delta": 500,
                },
            ]
        ),
        "metrics/observability_events.jsonl.gz": _gz_jsonl_bytes(
            [
                {"event_id": "e1", "ts_ns": ts_in_week_ns, "severity": "warn", "event_type": "hbm_high_water"},
                {"event_id": "e2", "ts_ns": ts_out_week_ns, "severity": "critical", "event_type": "old_alert"},
            ]
        ),
        "experiments/exp_001/experiment.json": _json_bytes(
            {
                "experiment": {
                    "experiment_id": "exp_001",
                    "name": "TP4 SLO Sweep",
                    "status": "COMPLETED",
                    "origin": "local",
                    "created_at": "2026-12-23T06:00:00Z",
                }
            }
        ),
        "experiments/exp_001/runs/run_001/run.json": _json_bytes(
            {
                "run": {
                    "run_id": "run_001",
                    "experiment_id": "exp_001",
                    "status": "COMPLETED",
                    "engine": "httpx",
                    "load_mode": "local_agent",
                    "started_at": "2026-12-23T06:00:00Z",
                    "ended_at": "2026-12-23T07:00:00Z",
                    "summary": {
                        "overall_verdict": "PASS",
                        "semantic_scope": "full",
                        "atomic_semantic_passed": True,
                        "model": "model-alpha",
                        "agg_output_tps": 1600.0,
                        "ttft_p50_ms": 80.0,
                        "ttft_p95_ms": 190.0,
                        "tpot_p95_ms": 24.5,
                        "hbm_peak_pct": 87.2,
                        "hbm_live_pct": 12.1,
                        "retracted_delta": 0,
                    },
                },
                "stages": [
                    {
                        "stage_id": "st_1",
                        "status": "COMPLETED",
                        "gate_verdict": "PASS",
                        "metrics": {
                            "agg_output_tps": 1600.0,
                            "cache_hit_rate": 0.72,
                            "empty_content_count": 0,
                            "tag_leak_count": 1,
                            "finish_length_count": 2,
                            "ttft_gt_120s_count": 0,
                            "extra": {
                                "goodput": {"goodput_rps": 14.5},
                                "spec_accept_rate": 0.71,
                                "slo_knee_search": {
                                    "status": "bracketed",
                                    "knee_request_rate_rps": 16.2,
                                    "max_goodput_rps": 14.5,
                                },
                            },
                        },
                    },
                    {
                        "stage_id": "st_2",
                        "status": "FAILED",
                        "gate_verdict": "FAIL",
                        "error": {"layer": "target_llm", "code": "HTTP_503", "retryable": True},
                    },
                ],
            }
        ),
        "experiments/exp_001/runs/run_001/environment_snapshot.json": _json_bytes(
            {
                "schema_version": "inferbench.env_snapshot.v1",
                "capture_timing": "at_run_start",
                "nodes": [
                    {"node_id": "node-a", "host_ip": "10.20.30.40", "vendor": "hygon", "card_count": 8, "hbm_per_card_gib": 128.0}
                ],
                "services": [
                    {
                        "service_id": "svc-1",
                        "architecture": "tp4",
                        "models": ["model-alpha"],
                        "members": [{"node_id": "node-a", "physical_device_indices": [0, 1, 2, 3]}],
                    }
                ],
            }
        ),
        "studies/STU-1/study_bundle.json": _json_bytes(
            {
                "study": {
                    "study_id": "STU-1",
                    "name": "72B Multi-Arm Matrix",
                    "status": "PROMOTED",
                    "topology_mode": "multi_arm_matrix",
                    "final_verdict_type": "SINGLE_WINNER",
                    "verdict_rationale": "PD arm dominates latency and goodput with PASS quality gate.",
                    "s4_verification_status": "PASSED",
                    "publication_status": "PUBLISHED",
                    "origin": "local",
                    "winner_arm_ids_json": json.dumps(["a2"]),
                },
                "tracks": [{"track_id": "tr1", "name": "Main"}],
                "waves": [{"wave_id": "w1", "track_id": "tr1", "wave_no": 1, "name": "Wave 1"}],
                "arms": [
                    {
                        "arm_id": "a1",
                        "wave_id": "w1",
                        "label": "TP4-Control",
                        "role": "control",
                        "status": "COMPLETED",
                        "verdict": "PASS_GREEN",
                        "verdict_detail_json": json.dumps(
                            {
                                "metrics": {
                                    "goodput_tok_s_per_gpu": 160.0,
                                    "agg_output_tps": 1280.0,
                                    "ttft_p95_ms": 210.0,
                                    "tpot_p95_ms": 24.0,
                                    "hbm_peak_pct": 85.0,
                                    "quality_pass_rate": 0.90,
                                }
                            }
                        ),
                    },
                    {
                        "arm_id": "a2",
                        "wave_id": "w1",
                        "label": "PD-Disagg",
                        "role": "challenger",
                        "status": "COMPLETED",
                        "verdict": "PASS_GREEN",
                        "verdict_detail_json": json.dumps(
                            {
                                "metrics": {
                                    "goodput_tok_s_per_gpu": 198.0,
                                    "agg_output_tps": 1584.0,
                                    "ttft_p95_ms": 145.0,
                                    "tpot_p95_ms": 19.0,
                                    "hbm_peak_pct": 88.0,
                                    "quality_pass_rate": 0.92,
                                }
                            }
                        ),
                    },
                    {
                        "arm_id": "a3",
                        "wave_id": "w1",
                        "label": "DP4-Balanced",
                        "role": "challenger",
                        "status": "COMPLETED",
                        "verdict": "PASS_YELLOW",
                        "verdict_detail_json": json.dumps(
                            {
                                "metrics": {
                                    "goodput_tok_s_per_gpu": 175.0,
                                    "agg_output_tps": 1400.0,
                                    "ttft_p95_ms": 160.0,
                                    "tpot_p95_ms": 21.5,
                                    "hbm_peak_pct": 82.0,
                                    "quality_pass_rate": 0.89,
                                }
                            }
                        ),
                    },
                    {
                        "arm_id": "a4",
                        "wave_id": "w1",
                        "label": "Aggressive-Quant",
                        "role": "challenger",
                        "status": "COMPLETED",
                        "verdict": "FAIL_RED",
                        "verdict_detail_json": json.dumps(
                            {
                                "metrics": {
                                    "goodput_tok_s_per_gpu": 220.0,
                                    "agg_output_tps": 1760.0,
                                    "ttft_p95_ms": 135.0,
                                    "tpot_p95_ms": 17.5,
                                    "hbm_peak_pct": 76.0,
                                    "quality_pass_rate": 0.78,
                                }
                            }
                        ),
                    },
                    {
                        "arm_id": "a5",
                        "wave_id": "w1",
                        "label": "Run-Joined-Arm",
                        "role": "challenger",
                        "status": "COMPLETED",
                        "verdict": "INCOMPARABLE",
                        "verdict_detail_json": "{}",
                    },
                ],
                "arm_runs": [{"arm_id": "a5", "run_id": "run_001", "is_active": True}],
                "waivers": [{"waiver_id": "wv1", "arm_id": "a3", "waiver_code": "MINOR_ENV_DRIFT"}],
            }
        ),
        "studies/STU-2/study_bundle.json": _json_bytes(
            {
                "study": {
                    "study_id": "STU-2",
                    "name": "Dual-Pool Complementary",
                    "status": "COMPLETED",
                    "topology_mode": "two_arm_ab",
                    "final_verdict_type": "DUAL_POOL_COMPLEMENTARY",
                    "publication_status": "SEALED",
                    "winner_arm_ids": ["b1", "b2"],
                    "routing_split_policy": {"split_concurrency_c_star": 24},
                },
                "arms": [
                    {
                        "arm_id": "b1",
                        "label": "Low-Conc-TP4",
                        "role": "control",
                        "status": "COMPLETED",
                        "verdict": "PASS_GREEN",
                        "verdict_detail": {"metrics": {"goodput_tok_s_per_gpu": 150.0, "ttft_p95_ms": 95.0, "hbm_peak_pct": 72.0}},
                    },
                    {
                        "arm_id": "b2",
                        "label": "High-Conc-PD",
                        "role": "challenger",
                        "status": "COMPLETED",
                        "verdict": "PASS_GREEN",
                        "verdict_detail": {"metrics": {"goodput_tok_s_per_gpu": 210.0, "ttft_p95_ms": 170.0, "hbm_peak_pct": 89.0}},
                    },
                ],
                "waivers": [],
            }
        ),
    }


def _make_history_facts(week_code: str, *, peak: float, gp: float, knee: float, succ: float, prs: int) -> dict[str, Any]:
    return {
        "schema_version": FACTS_SCHEMA_VERSION,
        "week_code": week_code,
        "mirrors": {
            "run_count": 4,
            "success_rate": succ,
            "instance_metrics": {
                "exclusive_goodput_tok_s_per_gpu_avg": gp - 15.0,
                "hbm_pct_peak_max": 86.0,
                "kv_cache_pct_peak_max": 72.0,
                "retracted_delta_total": 1,
            },
            "telemetry_rollup": {"card_util_avg_pct_avg": 64.0, "hbm_peak_pct_max": 86.0, "kv_cache_pct_max": 72.0},
            "studies": {"study_count": 1},
            "quality_anomaly_counts": {
                "empty_content_count": 0,
                "tag_leak_count": 1,
                "finish_length_count": 1,
                "ttft_gt_120s_count": 0,
            },
            "compute_output": {
                "peak_tok_s_per_card": peak,
                "peak_goodput_tok_s_per_card": gp,
                "best_slo_knee_request_rate_rps": knee,
                "avg_hbm_peak_pct": 78.0,
                "avg_cache_hit_rate": 0.65,
                "bench_card_hours_measured": 28.0,
            },
        },
        "publications": {"publication_count": 1, "gate_counts": {"PASS": 1}},
        "github": {
            "merged_pr_count": prs,
            "pr_category_counts": {"eval_fidelity": 1, "orchestration_ops": max(0, prs - 1)},
            "issues_closed_count": prs,
            "issue_to_pr_cycle_hours": {"median": 20.0},
        },
    }


_FORBIDDEN_VISIBLE_TOKENS: tuple[str, ...] = (
    "--history-facts",
    "--mirror-tar",
    "inferbench.weekly_facts.v2",
    "inferbench.mirror.v2",
    "tuning-evidence-publication/v2",
    "study_bundle.json",
    "node_telemetry_rollup",
    "card_ownership=exclusive",
    "ErrorEnvelope",
    "multi_arm_matrix",
    "two_arm_ab",
    "SINGLE_WINNER",
    "DUAL_POOL_COMPLEMENTARY",
    "PASS_GREEN",
    "PASS_YELLOW",
    "FAIL_RED",
    "INCOMPARABLE",
    "S4 PASSED",
    "target_llm:",
    "retracted",
    "置信 high",
    "置信 medium",
    "MINOR_CACHE_DELTA",
    "MINOR_ENV_DRIFT",
    "long_cot_truncation_watch",
    "retracted_spike_at_burst",
)


def _assert_valid_html_and_svgs(html_doc: str, *, min_svgs: int = 8) -> list[ET.Element]:
    assert html_doc.startswith("<!DOCTYPE html>")
    assert '<html lang="zh-CN">' in html_doc
    # Requirement #5: ZERO standalone "CTO" anywhere in rendered HTML UI copy (allows words like "collector")
    assert re.search(r"(?<![a-zA-Z])cto(?![a-zA-Z])", html_doc, re.IGNORECASE) is None
    # Offline self-contained: no external href/src/@import URLs, no inline onclick
    assert not re.search(r'<(?:link|script)[^>]+(?:href|src)\s*=\s*["\']https?://', html_doc, re.IGNORECASE)
    assert "@import" not in html_doc
    assert "onclick=" not in html_doc.lower()

    # Zero script/schema/enum leakage in visible HTML text and SVG titles/tooltips
    stripped = re.sub(r"<style\b[^>]*>.*?</style>", "", html_doc, flags=re.DOTALL | re.IGNORECASE)
    stripped = re.sub(r"<script\b[^>]*>.*?</script>", "", stripped, flags=re.DOTALL | re.IGNORECASE)
    for tok in _FORBIDDEN_VISIBLE_TOKENS:
        assert tok not in stripped, f"Forbidden internal token leaked into HTML: {tok!r}"

    svgs = re.findall(r"<svg\b[^>]*>.*?</svg>", html_doc, re.DOTALL)
    assert len(svgs) >= min_svgs
    parsed = [ET.fromstring(chunk) for chunk in svgs]
    for el in parsed:
        vb = el.attrib.get("viewBox", "")
        assert re.fullmatch(r"\d+ \d+ \d+ \d+", vb), f"Non-integer viewBox: {vb!r}"
    assert "{'" not in html_doc
    assert "chart-tooltip" in html_doc

    # Verify inline JS syntax when node is available
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", html_doc, re.DOTALL)
    assert len(scripts) == 1
    if shutil.which("node"):
        proc = subprocess.run(["node", "--check", "-"], input=scripts[0], text=True, capture_output=True, check=False)
        assert proc.returncode == 0, proc.stderr
    return parsed


def test_mirror_v2_four_domains_and_high_dim_studies(tmp_path: Path) -> None:
    archive = _build_mirror_v2_tar(tmp_path / "mirror.tar.gz", _sample_mirror_entries())
    _, start_utc, end_utc = resolve_week_window(week="2026-W52")
    res = parse_mirror_archives([archive], start_utc=start_utc, end_utc=end_utc, verify_hashes=True)

    assert res["archives"][0]["schema_version"] == "inferbench.mirror.v2"
    assert res["archives"][0]["integrity_verified"] is True
    assert len(res["instance_metrics"]["instances"]) == 2
    assert res["instance_metrics"]["exclusive_output_tok_s_per_gpu_peak"] == 180.5
    assert res["instance_metrics"]["exclusive_goodput_tok_s_per_gpu_peak"] == 150.25
    assert res["instance_metrics"]["retracted_delta_total"] == 2
    assert len(res["telemetry_rollup"]["nodes"]) == 1
    assert res["telemetry_rollup"]["nodes"][0]["node_id"] == "node-a"

    st = res["studies"]
    assert st["study_count"] == 2
    by_v = {v["vendor"]: v for v in res["cluster_state"]["by_vendor"]}
    assert by_v["hygon"]["online_cards"] == 8 and by_v["hygon"]["total_cards"] == 8
    assert by_v["ascend"]["online_cards"] == 0 and by_v["ascend"]["total_cards"] == 8
    s1 = next(x for x in st["studies"] if x["study_id"] == "STU-1")
    arms_by_id = {a["arm_id"]: a for a in s1["arms"]}
    assert arms_by_id["a2"]["is_winner"] is True
    assert arms_by_id["a2"]["is_pareto_optimal"] is True
    assert arms_by_id["a2"]["delta_vs_control_pct"]["goodput_tok_s_per_gpu"] == 23.75
    assert arms_by_id["a2"]["delta_vs_control_pct"]["ttft_p95_ms"] == -30.95
    assert arms_by_id["a3"]["waivers"] == ["MINOR_ENV_DRIFT"]
    # FAIL_RED and INCOMPARABLE must not appear on the Pareto frontier
    assert arms_by_id["a4"]["is_pareto_optimal"] is False
    assert arms_by_id["a5"]["is_pareto_optimal"] is False
    # a5 joined metrics from linked completed run_001
    assert arms_by_id["a5"]["metrics"]["agg_output_tps"] == 1600.0
    assert arms_by_id["a5"]["metrics"]["goodput_tok_s_per_gpu"] == 400.0

    s2 = next(x for x in st["studies"] if x["study_id"] == "STU-2")
    assert s2["final_verdict_type"] == "DUAL_POOL_COMPLEMENTARY"
    assert s2["routing_split_policy"]["split_concurrency_c_star"] == 24
    assert scan_for_leaks(res) == []


def test_archive_security_and_no_backward_compat(tmp_path: Path) -> None:
    bad_hdr = _build_mirror_v2_tar(tmp_path / "bad_hdr.tar.gz", _sample_mirror_entries(), corrupt_header_sha=True)
    with pytest.raises(ValueError, match="header_sha256 mismatch"):
        parse_mirror_archives([bad_hdr], verify_hashes=True)

    bad_file = _build_mirror_v2_tar(
        tmp_path / "bad_file.tar.gz", _sample_mirror_entries(), corrupt_file_sha="cluster_state/nodes.json"
    )
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        parse_mirror_archives([bad_file], verify_hashes=True)

    for fname, entries, pattern in (
        (
            "v1.tar.gz",
            [
                ("header.json", _json_bytes({"schema_version": "inferbench.export.v1"})),
                ("manifest.json", _json_bytes({"schema_version": "inferbench.export.v1", "files": []})),
            ],
            "inferbench.mirror.v2",
        ),
        ("no_hdr.tar.gz", [("manifest.json", _json_bytes({"schema_version": "inferbench.mirror.v2"}))], "header.json"),
        ("no_man.tar.gz", [("header.json", _json_bytes({"schema_version": "inferbench.mirror.v2"}))], "manifest.json"),
    ):
        tp = tmp_path / fname
        with tarfile.open(tp, "w:gz") as tf:
            for member_name, raw in entries:
                info = tarfile.TarInfo(name=member_name)
                info.size = len(raw)
                tf.addfile(info, io.BytesIO(raw))
        with pytest.raises(ValueError, match=pattern):
            parse_mirror_archives([tp])

    entries_no_cs = {k: v for k, v in _sample_mirror_entries().items() if not k.startswith("cluster_state/")}
    obs_tar = _build_mirror_v2_tar(tmp_path / "obs_only.tar.gz", entries_no_cs)
    _, start_utc, end_utc = resolve_week_window(week="2026-W52")
    assert parse_mirror_archives([obs_tar], start_utc=start_utc, end_utc=end_utc)["compute_output"]["pool_scope"] == "observed_in_mirrors"


def test_history_loader_and_html_report_rendering(tmp_path: Path) -> None:
    hist_dir = tmp_path / "history"
    hist_dir.mkdir()
    for wk, peak, gp, knee, succ, prs in (
        ("2026-W49", 150.0, 120.0, 10.0, 0.50, 2),
        ("2026-W50", 165.0, 136.0, 12.5, 0.67, 3),
        ("2026-W51", 172.0, 144.0, 14.0, 0.75, 4),
    ):
        (hist_dir / f"{wk}.json").write_text(
            json.dumps(_make_history_facts(wk, peak=peak, gp=gp, knee=knee, succ=succ, prs=prs)), encoding="utf-8"
        )
    # Duplicate W51 and future W53 should be deduplicated / skipped
    dup_w51 = tmp_path / "dup_w51.json"
    dup_w51.write_text(
        json.dumps(_make_history_facts("2026-W51", peak=175.0, gp=146.0, knee=14.2, succ=0.75, prs=5)), encoding="utf-8"
    )
    (hist_dir / "2026-W53.json").write_text(
        json.dumps(_make_history_facts("2026-W53", peak=999.0, gp=999.0, knee=99.0, succ=1.0, prs=9)), encoding="utf-8"
    )

    archive = _build_mirror_v2_tar(tmp_path / "mirror.tar.gz", _sample_mirror_entries())
    pub_file = tmp_path / "pub.json"
    pub_file.write_text(
        json.dumps(
            {
                "contract_version": PUBLICATION_CONTRACT_VERSION,
                "publication_id": "pub_1",
                "campaign_id": "cmp_1",
                "week_code": "2026-W52",
                "stage": "S1",
                "summary_revision": 2,
                "technical_gate": "PASS",
                "comparisons": [
                    {
                        "metric_code": "goodput_tok_s_per_gpu",
                        "scenario_key": "chat",
                        "unit": "tok/s/card",
                        "baseline": 160.0,
                        "candidate": 198.0,
                        "delta_pct": 23.75,
                    }
                ],
                "quality_results": [{"suite_code": "intel_500", "pass_rate": 0.92, "passed_count": 460, "total_count": 500, "verdict": "PASS"}],
                "risk_flags": [],
            }
        ),
        encoding="utf-8",
    )
    gh_dir = tmp_path / "gh"
    gh_dir.mkdir()
    (gh_dir / "prs.json").write_text(
        json.dumps(
            [
                {
                    "number": 200,
                    "title": "feat(mirror): unified <script>alert(1)</script> export",
                    "state": "MERGED",
                    "mergedAt": "2026-12-23T12:00:00Z",
                }
            ]
        ),
        encoding="utf-8",
    )
    (gh_dir / "issues.json").write_text("[]", encoding="utf-8")
    (gh_dir / "releases.json").write_text("[]", encoding="utf-8")
    narrative_file = tmp_path / "narrative.json"
    narrative_file.write_text(
        json.dumps(
            {
                "key_judgments": [
                    {
                        "verdict": "PD-Disagg 可放量",
                        "detail": "相对基线提升明显 <script>alert(2)</script>",
                        "tone": "positive",
                    }
                ],
                "decisions": [
                    {
                        "action": "切换默认拓扑至 PD-Disagg",
                        "rationale": "双门禁通过且延迟下降",
                        "risk": "留意 HBM 91% 水位",
                    }
                ],
                "blockers": ["需确认目标利用率系数 η"],
                "tuning_insights": ["独占口径已剔除 shared 干扰值"],
                "next_week": ["推进节点升级"],
            }
        ),
        encoding="utf-8",
    )

    out_facts = tmp_path / "facts.json"
    out_html = tmp_path / "report.html"
    rc = collect_main(
        [
            "--week",
            "2026-W52",
            "--mirror-tar",
            str(archive),
            "--history-facts",
            str(hist_dir),
            "--history-facts",
            str(dup_w51),
            "--publication",
            str(pub_file),
            "--github-source",
            "json",
            "--github-dir",
            str(gh_dir),
            "--narrative",
            str(narrative_file),
            "--out-facts",
            str(out_facts),
            "--out-html",
            str(out_html),
        ]
    )
    assert rc == 0
    facts = json.loads(out_facts.read_text(encoding="utf-8"))
    assert [p["week_code"] for p in facts["history_series"]] == ["2026-W49", "2026-W50", "2026-W51", "2026-W52"]
    assert facts["delta_vs_previous"]["previous_week_code"] == "2026-W51"
    assert facts["delta_vs_previous"]["peak_goodput_tok_s_per_card_delta"] == pytest.approx(4.25)

    html_doc = out_html.read_text(encoding="utf-8")
    _assert_valid_html_and_svgs(html_doc, min_svgs=14)
    assert "data-arm-id=" in html_doc
    assert "data-tip=" in html_doc
    assert "arm-inspector" in html_doc
    assert "arm-toolbar" in html_doc
    assert "trends-stack" in html_doc
    assert "cluster-kpi-strip" in html_doc
    # Multi-week trends section must stay strictly single-column (no side-by-side grid-2)
    trends_m = re.search(r'<section id="trends".*?</section>', html_doc, re.DOTALL)
    assert trends_m is not None
    assert "grid-2" not in trends_m.group(0)
    assert "pair-equal" not in trends_m.group(0)
    assert "双赢区" in html_doc
    assert "全池统计" in html_doc
    assert "分流拐点 24 并发" in html_doc
    assert "已排除 1 个共享卡混部服务" in html_doc
    assert "海光 Hygon" in html_doc
    assert "服务过载拒流" in html_doc
    assert "PD-Disagg 可放量" in html_doc
    assert "切换默认拓扑至 PD-Disagg" in html_doc
    assert "feat(mirror):" not in html_doc
    assert "<script>alert(1)</script>" not in html_doc
    assert "<script>alert(2)</script>" not in html_doc
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_doc

    # Render-only mode (--in-facts + --narrative + --out-html)
    out_html2 = tmp_path / "rerender.html"
    assert collect_main(["--in-facts", str(out_facts), "--narrative", str(narrative_file), "--out-html", str(out_html2)]) == 0
    _assert_valid_html_and_svgs(out_html2.read_text(encoding="utf-8"))

    # Fail-closed leak check on narrative.json
    bad_narr = tmp_path / "bad_narrative.json"
    bad_narr.write_text(json.dumps({"key_judgments": ["ghp_abcdefghijklmnopqrstuvwxyz123456"]}), encoding="utf-8")
    blocked_html = tmp_path / "blocked.html"
    assert collect_main(["--in-facts", str(out_facts), "--narrative", str(bad_narr), "--out-html", str(blocked_html)]) == 2
    assert not blocked_html.exists()

    # Invalid history schema rejected strictly
    bad_hist = tmp_path / "bad_hist.json"
    bad_hist.write_text(json.dumps({"schema_version": "legacy.v1", "week_code": "2026-W50"}), encoding="utf-8")
    with pytest.raises(ValueError, match=FACTS_SCHEMA_VERSION):
        load_history_facts([bad_hist], current_facts=facts)

    # Single-week HTML graceful render
    single = _make_history_facts("2026-W52", peak=180.0, gp=150.0, knee=16.0, succ=0.8, prs=3)
    single["window"] = {"start_utc": "2026-12-20T16:00:00Z", "end_utc": "2026-12-27T16:00:00Z"}
    single["history_series"] = [extract_week_trend_point(single)]
    _assert_valid_html_and_svgs(render_html_report(single))


def test_real_mirror_exporter_round_trip(tmp_path: Path) -> None:
    from inferbench.adapters.export.mirror_exporter import MirrorExporter
    from inferbench.interfaces.control_api import ControlPlaneService
    from inferbench.ports.export import MirrorExportScope

    svc = ControlPlaneService(
        state_dir=tmp_path / "state",
        cluster_token="roundtrip-secret-tok",
        auto_start_fleet_observer=False,
    )
    svc.register_node(
        {
            "node_id": "rt-node-1",
            "host_ip": "203.0.113.10",
            "arch": "x86_64",
            "vendor": "hygon",
            "card_count": 8,
            "capabilities": {"card_model": "BW1100", "hbm_per_card_gib": 128.0},
        }
    )
    plan = svc.plan_experiment({"name": "roundtrip-exp", "stages": [{"stage_name": "s1", "node_id": "rt-node-1", "profile": "ab"}]})
    exp_id = plan["experiment"]["experiment_id"]
    exporter = MirrorExporter(
        svc.repo,
        artifact_root=svc.artifacts_dir,
        telemetry_db_path=svc.telemetry_store.db_path,
        service_repo=svc.service_repo,
    )
    archive_path, _manifest = exporter.export_to_tar(
        MirrorExportScope(mode="experiments", experiment_ids=(exp_id,), include_offline_nodes=True),
        output_dir=tmp_path / "out",
    )
    out_facts = tmp_path / "facts.json"
    out_html = tmp_path / "report.html"
    rc = collect_main(
        [
            "--mirror-tar",
            str(archive_path),
            "--github-source",
            "none",
            "--out-facts",
            str(out_facts),
            "--out-html",
            str(out_html),
        ]
    )
    assert rc == 0
    facts = json.loads(out_facts.read_text(encoding="utf-8"))
    assert facts["schema_version"] == FACTS_SCHEMA_VERSION
    assert facts["mirrors"]["archives"][0]["schema_version"] == "inferbench.mirror.v2"
    assert facts["mirrors"]["compute_output"]["pool_total_cards"] == 8
    _assert_valid_html_and_svgs(out_html.read_text(encoding="utf-8"))


def test_publication_v2_and_github_and_redaction(tmp_path: Path) -> None:
    qdir = tmp_path / "quarantine"
    qdir.mkdir()
    bad_q = qdir / "raw.json"
    bad_q.write_text(json.dumps({"contract_version": PUBLICATION_CONTRACT_VERSION}), encoding="utf-8")
    res = parse_publication_v2([bad_q], week_code="2026-W52")
    assert any(e.startswith("FORBIDDEN_QUARANTINE_INPUT:") for e in res["errors"])

    assert classify_change("fix(loadgen): align parity KL metric") == "credibility_bugfix"
    assert classify_change("feat(mirror): unified mirror.v2 export") == "orchestration_ops"
    assert classify_change("feat(catalog): add 500 intel benchmark") == "eval_fidelity"

    _, start_utc, end_utc = resolve_week_window(week="2026-W52")
    gh = summarize_github_activity(
        prs=[{"number": 161, "title": "feat(mirror): v2", "state": "MERGED", "mergedAt": "2026-12-23T12:00:00Z", "body": "Closes #150"}],
        issues=[{"number": 150, "title": "bug", "state": "CLOSED", "createdAt": "2026-12-23T00:00:00Z", "closedAt": "2026-12-23T12:00:00Z"}],
        releases=[{"tagName": "v2.0.0", "name": "v2.0.0", "publishedAt": "2026-12-25T08:00:00Z"}],
        start_utc=start_utc,
        end_utc=end_utc,
    )
    assert gh["issue_to_pr_cycle_hours"] == {"sample_count": 1, "median": 12.0, "p90": 12.0}
    gh_snake = summarize_github_activity(
        prs=[{"number": 1, "title": "legacy", "state": "MERGED", "merged_at": "2026-12-23T12:00:00Z"}],
        issues=[{"number": 2, "title": "legacy", "state": "CLOSED", "created_at": "2026-12-23T00:00:00Z", "closed_at": "2026-12-23T12:00:00Z"}],
        releases=[{"tag_name": "v1.0.0", "published_at": "2026-12-25T08:00:00Z"}],
        start_utc=start_utc,
        end_utc=end_utc,
    )
    assert gh_snake["merged_pr_count"] == 0 and gh_snake["release_count"] == 0

    delta = compute_wow_delta(
        {"mirrors": {"compute_output": {"peak_tok_s_per_card": 180.5, "avg_hbm_peak_pct": None}, "run_count": 5}},
        {"week_code": "2026-W51", "mirrors": {"compute_output": {"peak_tok_s_per_card": 150.0, "avg_hbm_peak_pct": 80.0}, "run_count": 3}},
    )
    assert delta["peak_tok_s_per_card_delta"] == 30.5 and delta["avg_hbm_peak_pct_delta"] is None

    redacted = redact_text("ghp_abcdefghijklmnopqrstuvwxyz123456 ib_supersecret_token_value_12345 http://10.9.8.7:8800/v1?ticket=abcd1234 http://203.0.113.50:8800")
    assert "ghp_" not in redacted and "10.9.8.7" not in redacted and "203.0.113.50" in redacted
    assert find_local_paths({"p": "/Users/alice/foo"}) == ["LOCAL_PATH:$.p"]


def test_local_control_api_and_removed_cli_flags(tmp_path: Path, monkeypatch: Any) -> None:
    payloads = {
        "/v1/health": {"version": "2.0.0", "runtime_mode": "normal"},
        "/v1/nodes": [{"node_id": "n1", "status": "online", "agent_version": "2.0.0"}],
        "/v1/services": {"services": [{"service_id": "svc-1"}]},
        "/v1/studies": {"studies": [{"study_id": "S1", "status": "PROMOTED"}]},
        "/v1/observability/overview": {"node_counts": {"total": 1, "online": 1}, "active_run_ids": ["r1"], "alerts_1h": {"warn": 1}},
        "/v1/mirrors/compare?left=b1&right=b2": {"left": {"snapshot_id": "b1"}, "right": {"snapshot_id": "b2"}, "nodes": {"added": ["n2"], "removed": []}},
    }

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps(payloads.get(self.path, {})).encode("utf-8")
            self.send_response(200 if self.path in payloads else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("TEST_WK_TOK", "tok-123")
        res = collect_local_control(f"http://127.0.0.1:{port}", "TEST_WK_TOK", compare_left="b1", compare_right="b2")
    finally:
        server.shutdown()
        server.server_close()
    assert res["errors"] == [] and res["mirror_compare"]["nodes_added"] == 1

    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    for flag in ("--export-tar", "--out-skeleton", "--previous-facts"):
        proc = subprocess.run(
            [sys.executable, str(_REPO_ROOT / "scripts" / "weekly_report" / "collect_facts.py"), flag, "x"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 2
        assert f"unrecognized arguments: {flag}" in proc.stderr
    assert not (_REPO_ROOT / ".agents" / "skills" / "inferbench-weekly-report").exists()
    time.sleep(0.01)


def test_humanize_helpers() -> None:
    assert humanize_vendor("hygon") == "海光 Hygon"
    assert humanize_vendor("ascend") == "昇腾 Ascend"
    assert humanize_verdict("PASS_GREEN") == ("达标通过", "pill-teal")
    assert humanize_verdict("FAIL_RED") == ("未达标拦截", "pill-crimson")
    assert humanize_verdict("DUAL_POOL_COMPLEMENTARY") == ("建议分场景并行", "pill-amber")
    assert humanize_verdict("MYSTERIOUS_ENUM") == ("待核查", "pill-slate")
    assert humanize_error_code("HTTP_503") == "服务过载拒流（HTTP 503）"
    assert humanize_error_layer("target_llm") == "推理服务侧"
    assert humanize_risk_flag("long_cot_truncation_watch") == "长思考回答易被截断"
    assert humanize_waiver("MINOR_CACHE_DELTA") == "缓存微小波动豁免"
    assert humanize_waiver("SOME_NEW_WAIVER") == "条件豁免"
    assert humanize_suite("intel_500") == "500 题综合能力评测"
    assert humanize_campaign_name("cmp_hygon_72b_pd") == "海光 72B P/D 分离"
    assert humanize_campaign_name("cmp_ascend_32b_quant") == "昇腾 32B 量化"
    assert humanize_scenario("chat_16k") == "长对话 16K"
    assert humanize_pr_title("feat(mirror): unified export") == "unified export"
    assert humanize_pr_title("fix(loadgen): align <script>alert(1)</script>") == "align <script>alert(1)</script>"
    assert (
        humanize_cli_params("tp=4, prefix_cache=on, pd_split=1P1D, spec=mtp, quant=fp8_e4m3, kv_fp8=on, conc_band=low")
        == "4 卡张量并行 · 开启前缀缓存 · P/D 分离（1P1D） · 多词元投机解码 · FP8 权重量化 · KV 缓存 FP8 · 低并发档"
    )
