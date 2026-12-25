"""Offline tests for scripts/weekly_report CTO weekly report collector."""

from __future__ import annotations

import io
import json
import sys
import tarfile
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))

from weekly_report.collect_facts import main as collect_main  # noqa: E402
from weekly_report.parsers import (  # noqa: E402
    PUBLICATION_CONTRACT_VERSION,
    classify_change,
    parse_export_archives,
    parse_publication_v2,
    summarize_github_activity,
)
from weekly_report.redaction import (  # noqa: E402
    find_local_paths,
    redact_text,
    resolve_week_window,
    scan_for_leaks,
)


def _add_json(tf: tarfile.TarFile, name: str, payload: dict) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    info = tarfile.TarInfo(name=name)
    info.size = len(raw)
    tf.addfile(info, io.BytesIO(raw))


def _build_sample_export_tar(path: Path) -> Path:
    with tarfile.open(path, "w:gz") as tf:
        _add_json(
            tf,
            "manifest.json",
            {
                "schema_version": "inferbench.export.v1",
                "compat_mode": "tuning-ledger-v2",
                "export_id": "expbundle_001",
                "generated_at": "2026-12-25T10:00:00Z",
            },
        )
        _add_json(
            tf,
            "experiments/exp_001/experiment.json",
            {
                "experiment": {
                    "experiment_id": "exp_001",
                    "name": "BW1100 TP4 vs DP4",
                    "status": "COMPLETED",
                    "origin": "imported",
                    "created_at": "2026-12-23T06:00:00Z",
                    "finished_at": "2026-12-23T08:00:00Z",
                }
            },
        )
        _add_json(
            tf,
            "experiments/exp_001/runs/run_001/run.json",
            {
                "run": {
                    "run_id": "run_001",
                    "experiment_id": "exp_001",
                    "status": "COMPLETED",
                    "engine": "httpx",
                    "load_mode": "local_agent",
                    "started_at": "2026-12-23T06:10:00Z",
                    "ended_at": "2026-12-23T07:00:00Z",
                    "summary": {
                        "throughput_tok_s": 1420.5,
                        "goodput_tok_s": 1180.0,
                        "slo_knee_concurrency": 32,
                        "cache_hit_rate": 0.64,
                        "ttft_p95_ms": 210.0,
                        "tpot_p95_ms": 28.5,
                        "hbm_peak_pct": 86.2,
                    },
                },
                "stages": [
                    {
                        "stage_id": "st_1",
                        "status": "COMPLETED",
                        "gate_verdict": "PASS",
                        "error": None,
                    }
                ],
            },
        )
        _add_json(
            tf,
            "experiments/exp_001/runs/run_001/environment_snapshot.json",
            {
                "schema_version": "inferbench.env_snapshot.v1",
                "capture_timing": "at_run_start",
                "nodes": [
                    {
                        "node_id": "node-a",
                        "host_ip": "10.20.30.40",
                        "vendor": "hygon",
                        "card_count": 8,
                        "hbm_per_card_gib": 128.0,
                    }
                ],
                "services": [
                    {
                        "service_id": "svc-1",
                        "architecture": "tp4",
                        "models": ["model-alpha"],
                        "members": [
                            {
                                "node_id": "node-a",
                                "physical_device_indices": [0, 1, 2, 3],
                            }
                        ],
                    }
                ],
            },
        )
        _add_json(
            tf,
            "experiments/exp_001/runs/run_002/run.json",
            {
                "run": {
                    "run_id": "run_002",
                    "experiment_id": "exp_001",
                    "status": "FAILED",
                    "engine": "sglang_bench",
                    "load_mode": "remote",
                    "started_at": "2026-12-24T06:10:00Z",
                    "ended_at": "2026-12-24T06:30:00Z",
                    "summary": {},
                },
                "stages": [
                    {
                        "stage_id": "st_2",
                        "status": "FAILED",
                        "gate_verdict": "FAIL",
                        "error": {"code": "TOKENIZER_MISSING", "message": "missing local tokenizer"},
                    }
                ],
            },
        )
        # Out-of-window run should be excluded when week window is applied.
        _add_json(
            tf,
            "experiments/exp_001/runs/run_old/run.json",
            {
                "run": {
                    "run_id": "run_old",
                    "experiment_id": "exp_001",
                    "status": "COMPLETED",
                    "engine": "httpx",
                    "load_mode": "remote",
                    "started_at": "2026-12-01T01:00:00Z",
                    "ended_at": "2026-12-01T02:00:00Z",
                    "summary": {},
                },
                "stages": [],
            },
        )
    return path


def test_resolve_week_window_utc8() -> None:
    wk, start_utc, end_utc = resolve_week_window(week="2026-W52")
    assert wk == "2026-W52"
    # 2026-12-21 00:00+08:00 == 2026-12-20 16:00:00Z
    assert start_utc.isoformat() == "2026-12-20T16:00:00+00:00"
    assert end_utc.isoformat() == "2026-12-27T16:00:00+00:00"


def test_redaction_and_leak_scanner() -> None:
    sample = "token=sk-abcdefghijklmnop12345 host=10.20.30.40 doc=203.0.113.10 dsn=postgres://user:secretpw@db:5432/x"
    redacted = redact_text(sample)
    assert "sk-abcdefghijklmnop12345" not in redacted
    assert "10.20.30.40" not in redacted
    assert "secretpw" not in redacted
    assert "203.0.113.10" in redacted

    dirty = {"prompt": "raw user text", "api_key": "abc", "note": "see 10.9.8.7"}
    findings = scan_for_leaks(dirty)
    assert any(f.startswith("FORBIDDEN_BODY_KEY:") for f in findings)
    assert any(f.startswith("SECRET_KEY:") for f in findings)
    assert any(f.startswith("NON_DOC_IPV4:") for f in findings)

    benign = {"max_tokens": 2048, "prompt_tokens": 512, "note": "endpoint 203.0.113.5 example.invalid"}
    assert scan_for_leaks(benign) == []
    assert find_local_paths({"p": "/Users/alice/report.json"}) == ["LOCAL_PATH:$.p"]


def test_parse_export_archives_and_env_compat(tmp_path: Path) -> None:
    tar_path = _build_sample_export_tar(tmp_path / "export.tar.gz")
    _, start_utc, end_utc = resolve_week_window(week="2026-W52")
    res = parse_export_archives([tar_path], start_utc=start_utc, end_utc=end_utc)

    assert res["experiment_count"] == 1
    assert res["run_count"] == 2
    assert res["skipped_out_of_window"] == 1
    assert res["success_rate"] == 0.5
    assert res["origin_counts"] == {"imported": 2}
    assert res["env_snapshot_coverage"] == 1
    assert res["vendors_seen"] == {"hygon": 1}
    assert res["models_seen"] == ["model-alpha"]
    # TP4 service uses 4 allocated cards on an 8-card node, so per-card divisor must be 4 (not 8).
    comp = res["compute_output"]
    assert comp["pool_scope"] == "observed_in_exports"
    assert comp["observed_node_count"] == 1
    assert comp["observed_total_cards"] == 8
    assert comp["observed_total_hbm_gib"] == 1024.0
    assert comp["peak_throughput_tok_s"] == 1420.5
    assert comp["peak_tok_s_per_card"] == round(1420.5 / 4, 2)
    assert comp["peak_goodput_tok_s_per_card"] == round(1180.0 / 4, 2)
    assert comp["best_slo_knee_concurrency"] == 32.0
    assert comp["avg_cache_hit_rate"] == 0.64
    assert comp["bench_card_hours_measured"] == round((50.0 / 60.0) * 4, 2)
    run_001 = next(r for r in res["runs"] if r["run_id"] == "run_001")
    assert run_001["card_basis"] == "service_allocated"
    assert run_001["effective_cards"] == 4
    assert res["top_error_codes"] == [{"code": "TOKENIZER_MISSING", "count": 1}]
    assert scan_for_leaks(res) == []


def test_parse_export_archive_rejects_traversal_and_symlink(tmp_path: Path) -> None:
    bad_trav = tmp_path / "trav.tar.gz"
    with tarfile.open(bad_trav, "w:gz") as tf:
        _add_json(tf, "../escape.json", {"x": 1})
    with pytest.raises(ValueError, match="traversal"):
        parse_export_archives([bad_trav])

    bad_sym = tmp_path / "sym.tar.gz"
    with tarfile.open(bad_sym, "w:gz") as tf:
        info = tarfile.TarInfo(name="experiments/e1/experiment.json")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    with pytest.raises(ValueError, match="Unsafe tar member"):
        parse_export_archives([bad_sym])


def test_parse_publication_v2_filters_and_rejects_unsafe(tmp_path: Path) -> None:
    pub_dir = tmp_path / "pubs"
    pub_dir.mkdir()
    good = {
        "contract_version": PUBLICATION_CONTRACT_VERSION,
        "publication_id": "pub-001",
        "campaign_id": "camp-bw1100",
        "week_code": "2026-W52",
        "stage": "S1",
        "summary_revision": 2,
        "technical_gate": "PASS",
        "comparisons": [
            {
                "metric_code": "throughput_tok_s",
                "scenario_key": "c16",
                "unit": "tok/s",
                "baseline": 100.0,
                "candidate": 128.0,
                "delta_pct": 28.0,
                "baseline_n": 10,
                "candidate_n": 10,
                "reliability": "reliable",
            }
        ],
        "quality_results": [
            {
                "suite_code": "intel_500",
                "passed_count": 470,
                "total_count": 500,
                "pass_rate": 0.94,
                "verdict": "PASS",
            }
        ],
        "risk_flags": [],
        "document_sha256": "a" * 64,
    }
    other_week = dict(good, publication_id="pub-old", week_code="2026-W51")
    with_path = dict(good, publication_id="pub-path", campaign_id="/Users/alice/raw")
    (pub_dir / "good.json").write_text(json.dumps(good), encoding="utf-8")
    (pub_dir / "old.json").write_text(json.dumps(other_week), encoding="utf-8")
    (pub_dir / "bad_path.json").write_text(json.dumps(with_path), encoding="utf-8")

    q_dir = tmp_path / "quarantine"
    q_dir.mkdir()
    (q_dir / "raw.json").write_text(json.dumps(good), encoding="utf-8")

    res = parse_publication_v2([pub_dir, q_dir / "raw.json"], week_code="2026-W52")
    assert res["publication_count"] == 1
    assert res["skipped_other_week"] == 1
    assert res["gate_counts"] == {"PASS": 1}
    assert res["quality_verdict_counts"] == {"PASS": 1}
    assert any(e.startswith("LOCAL_PATH_FORBIDDEN:") for e in res["errors"])
    assert any(e.startswith("FORBIDDEN_QUARANTINE_INPUT:") for e in res["errors"])


def test_github_summary_classification_and_cycle_time() -> None:
    _, start_utc, end_utc = resolve_week_window(week="2026-W52")
    assert classify_change("feat(catalog): complete 25-atom MECE catalog") == "eval_fidelity"
    assert classify_change("fix(loadgen): align parity KL and SLO convergence") == "credibility_bugfix"
    assert classify_change("feat(orchestration): strongly typed ExecutionPolicy") == "orchestration_ops"
    assert classify_change("docs: add GLM tuning plan") == "docs_assets"

    prs = [
        {
            "number": 148,
            "title": "fix(loadgen): parity KL and SLO",
            "state": "MERGED",
            "labels": [],
            "mergedAt": "2026-12-25T05:00:00Z",
            "body": "Fixes #144",
        },
        {
            "number": 147,
            "title": "feat(catalog): 25-atom MECE catalog (#120)",
            "state": "MERGED",
            "labels": [],
            "mergedAt": "2026-12-25T04:00:00Z",
            "body": "",
        },
        {
            "number": 152,
            "title": "fix(web-ui): chinese stage titles",
            "state": "OPEN",
            "labels": [],
            "mergedAt": None,
            "body": "",
        },
    ]
    issues = [
        {
            "number": 144,
            "title": "fix(compose): engine mis-selection",
            "state": "CLOSED",
            "labels": [{"name": "bug"}],
            "createdAt": "2026-12-24T17:00:00Z",
            "closedAt": "2026-12-25T05:00:00Z",
        },
        {
            "number": 120,
            "title": "MECE catalog",
            "state": "CLOSED",
            "labels": [],
            "createdAt": "2026-12-24T04:00:00Z",
            "closedAt": "2026-12-25T04:00:00Z",
        },
        {
            "number": 151,
            "title": "feat(export-import): origin tags",
            "state": "OPEN",
            "labels": [{"name": "enhancement"}],
            "createdAt": "2026-12-25T09:00:00Z",
            "closedAt": None,
        },
    ]
    releases = [{"tagName": "v1.6.4", "name": "v1.6.4", "publishedAt": "2026-12-25T06:00:00Z"}]
    summary = summarize_github_activity(
        prs=prs,
        issues=issues,
        releases=releases,
        start_utc=start_utc,
        end_utc=end_utc,
    )
    assert summary["merged_pr_count"] == 2
    assert summary["open_pr_count"] == 1
    assert summary["issues_closed_count"] == 2
    assert summary["open_issue_backlog_count"] == 1
    assert summary["release_count"] == 1
    assert summary["pr_category_counts"] == {"credibility_bugfix": 1, "eval_fidelity": 1}
    # PR #148: 12h, PR #147: 24h -> median 18.0h
    assert summary["issue_to_pr_cycle_hours"]["sample_count"] == 2
    assert summary["issue_to_pr_cycle_hours"]["median"] == 18.0


def test_collect_cli_end_to_end_offline(tmp_path: Path) -> None:
    tar_path = _build_sample_export_tar(tmp_path / "export.tar.gz")
    gh_dir = tmp_path / "gh"
    gh_dir.mkdir()
    (gh_dir / "prs.json").write_text(
        json.dumps(
            [
                {
                    "number": 148,
                    "title": "fix(loadgen): parity KL",
                    "state": "MERGED",
                    "labels": [],
                    "mergedAt": "2026-12-25T05:00:00Z",
                    "body": "",
                }
            ]
        ),
        encoding="utf-8",
    )
    (gh_dir / "issues.json").write_text("[]", encoding="utf-8")
    (gh_dir / "releases.json").write_text(
        json.dumps([{"tagName": "v1.6.4", "name": "v1.6.4", "publishedAt": "2026-12-25T06:00:00Z"}]),
        encoding="utf-8",
    )
    out_facts = tmp_path / "out" / "2026-W52.facts.json"
    out_skel = tmp_path / "out" / "2026-W52.skeleton.md"

    rc = collect_main(
        [
            "--week",
            "2026-W52",
            "--export-tar",
            str(tar_path),
            "--github-source",
            "json",
            "--github-dir",
            str(gh_dir),
            "--out-facts",
            str(out_facts),
            "--out-skeleton",
            str(out_skel),
        ]
    )
    assert rc == 0
    facts = json.loads(out_facts.read_text(encoding="utf-8"))
    assert facts["schema_version"] == "inferbench.weekly_facts.v1"
    assert facts["exports"]["run_count"] == 2
    assert facts["github"]["merged_pr_count"] == 1
    assert scan_for_leaks(facts) == []

    skeleton = out_skel.read_text(encoding="utf-8")
    assert "## 0. 本周核心结论（TL;DR）" in skeleton
    assert "## 1. 调优效果（含防降智门禁）" in skeleton
    assert "## 2. 调优技术（机理、可复用沉淀与口径校正）" in skeleton
    assert "## 3. 平台建设（按技术杠杆聚合）" in skeleton
    assert "## 4. 智算资源产出能力与线上运行态势" in skeleton
    assert "### 4.1 智算资源产出能力（Compute Productivity）" in skeleton
    assert "### 4.3 平台工程支撑效率（辅助指标）" in skeleton
    assert "## 5. 下周重点与需 CTO 决策项" in skeleton
    assert "`v1.6.4`" in skeleton
