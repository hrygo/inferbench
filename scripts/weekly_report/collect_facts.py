#!/usr/bin/env python3
"""Collect sanitized facts and a CTO weekly report skeleton from offline/GitHub sources.

Zero third-party dependencies (pure Python 3.12 stdlib). Never connects to external
weekly-report PostgreSQL or reads quarantine/ raw packages.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Support direct execution (`python3 scripts/weekly_report/collect_facts.py`).
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from weekly_report.parsers import (  # type: ignore[import-not-found]
        parse_export_archives,
        parse_publication_v2,
        summarize_github_activity,
    )
    from weekly_report.redaction import (  # type: ignore[import-not-found]
        find_local_paths,
        resolve_week_window,
        sanitize_value,
        scan_for_leaks,
    )
else:
    from .parsers import (
        parse_export_archives,
        parse_publication_v2,
        summarize_github_activity,
    )
    from .redaction import (
        find_local_paths,
        resolve_week_window,
        sanitize_value,
        scan_for_leaks,
    )

FACTS_SCHEMA_VERSION = "inferbench.weekly_facts.v1"

_CATEGORY_LABELS = {
    "eval_fidelity": "评测保真与目录覆盖",
    "credibility_bugfix": "口径可信度与故障归因",
    "orchestration_ops": "编排、规模化与运维效率",
    "docs_assets": "文档、基线与工程资产",
    "other": "其他研发变更",
}


def _run_gh_json(args: Sequence[str], *, repo: str | None = None) -> list[dict[str, Any]]:
    cmd = ["gh", *args]
    if repo:
        cmd.extend(["--repo", repo])
    proc = subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=60)
    data = json.loads(proc.stdout or "[]")
    if not isinstance(data, list):
        raise ValueError(f"Expected JSON list from {' '.join(cmd[:3])}")
    return [row for row in data if isinstance(row, dict)]


def _load_github_inputs(
    *,
    source: str,
    github_dir: Path | None,
    repo: str | None,
    limit: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    if source == "none":
        return [], [], []
    if source == "json":
        if not github_dir or not github_dir.is_dir():
            raise ValueError("--github-dir must point to an existing directory when --github-source json")

        def _load_opt(name: str) -> list[dict[str, Any]]:
            fp = github_dir / name
            if not fp.is_file():
                return []
            raw = json.loads(fp.read_text(encoding="utf-8"))
            return [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []

        return _load_opt("prs.json"), _load_opt("issues.json"), _load_opt("releases.json")
    if source == "gh":
        prs = _run_gh_json(
            ["pr", "list", "--state", "all", "--limit", str(limit), "--json", "number,title,state,labels,mergedAt,body"],
            repo=repo,
        )
        issues = _run_gh_json(
            [
                "issue",
                "list",
                "--state",
                "all",
                "--limit",
                str(limit),
                "--json",
                "number,title,state,labels,createdAt,closedAt",
            ],
            repo=repo,
        )
        releases = _run_gh_json(
            ["release", "list", "--limit", "50", "--json", "tagName,name,publishedAt"],
            repo=repo,
        )
        return prs, issues, releases
    raise ValueError(f"Unsupported --github-source: {source}")


def _http_get_json(url: str, token: str | None) -> Any:
    headers = {"Accept": "application/json"}
    if token:
        headers["X-Cluster-Token"] = token
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))


def _collect_local_control(base_url: str, token_env: str) -> dict[str, Any]:
    root = base_url.rstrip("/")
    token = os.environ.get(token_env, "").strip() or None
    out: dict[str, Any] = {"source_tag": "本机控制面", "enabled": True, "errors": []}
    for key, path in (
        ("nodes", "/v1/nodes"),
        ("studies", "/v1/studies"),
        ("observability", "/v1/observability/overview"),
    ):
        try:
            payload = _http_get_json(f"{root}{path}", token)
            if key == "nodes" and isinstance(payload, Mapping):
                items = payload.get("nodes") or payload.get("items") or []
                online = sum(
                    1
                    for n in items
                    if isinstance(n, Mapping) and str(n.get("status") or "").lower() == "online"
                )
                out["nodes_summary"] = sanitize_value(
                    {"total": len(items), "online": online}
                )
            elif key == "studies" and isinstance(payload, Mapping):
                items = payload.get("studies") or payload.get("items") or []
                out["studies_summary"] = sanitize_value({"total": len(items)})
            elif key == "observability" and isinstance(payload, Mapping):
                out["observability_summary"] = sanitize_value(
                    {
                        "online_nodes": payload.get("online_nodes"),
                        "total_nodes": payload.get("total_nodes"),
                        "active_alerts": payload.get("active_alerts"),
                        "running_experiments": payload.get("running_experiments"),
                    }
                )
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            out["errors"].append(f"{key}:{type(exc).__name__}")
    return out


def render_markdown_skeleton(facts: Mapping[str, Any]) -> str:
    """Render a deterministic CTO weekly report Markdown skeleton from sanitized facts."""
    wk = facts["week_code"]
    win = facts["window"]
    exp = facts.get("exports") or {}
    comp = exp.get("compute_output") or {}
    pub = facts.get("publications") or {}
    gh = facts.get("github") or {}
    cp = facts.get("local_control") or {}

    lines = [
        f"# 算力平台运行与推理调优周报（{wk}）",
        "",
        f"> 统计窗口（UTC）：`{win['start_utc']}` ~ `{win['end_utc']}`  ",
        f"> 面向：技术型 CTO · 事实包 schema：`{facts['schema_version']}`",
        "",
        "## 0. 本周核心结论（TL;DR）",
        "",
        "| 维度 | 本周关键指标 | 来源 |",
        "|---|---|---|",
        (
            f"| 智算资源产出能力 | 观测卡 `{comp.get('observed_total_cards', 0)}` / "
            f"HBM `{comp.get('observed_total_hbm_gib') if comp.get('observed_total_hbm_gib') is not None else '[待接入]'}` GiB · "
            f"单卡峰值 `{comp.get('peak_tok_s_per_card') if comp.get('peak_tok_s_per_card') is not None else '[待接入]'}` tok/s/card · "
            f"Goodput `{comp.get('peak_goodput_tok_s_per_card') if comp.get('peak_goodput_tok_s_per_card') is not None else '[待接入]'}` tok/s/card | `[导出快照实测]` |"
        ),
        f"| 调优战果 | 封板修订 `{pub.get('publication_count', 0)}` 个；门禁分布 `{pub.get('gate_counts') or '[待接入]'}` | `[证据仓封板]` |",
        f"| 线上运行 | 实验 `{exp.get('experiment_count', 0)}` / Run `{exp.get('run_count', 0)}`；完成率 `{exp.get('success_rate') if exp.get('success_rate') is not None else '[待接入]'}` | `[导出快照实测]` |",
        f"| 平台建设 | 合并 PR `{gh.get('merged_pr_count', 0)}` 个；关闭 Issue `{gh.get('issues_closed_count', 0)}` 个；Release `{gh.get('release_count', 0)}` 个 | `[GitHub]` |",
        "| 关键阻塞 | `[待人工裁决：卡住算力产出或调优结论的 1-3 个问题]` | `[待人工裁决]` |",
        "",
        "## 1. 调优效果（含防降智门禁）",
        "",
    ]

    pubs = pub.get("publications") or []
    if pubs:
        lines.extend(
            [
                "| Publication / Campaign | Stage | Rev | 技术门禁 | 质量门禁 | 关键对比项 | 风险标记 |",
                "|---|---|---|---|---|---|---|",
            ]
        )
        for p in pubs:
            comps = ", ".join(
                f"{c['metric_code']}:{c['delta_pct']}%"
                for c in (p.get("comparisons") or [])[:3]
            ) or "-"
            qrs = ", ".join(
                f"{q['suite_code']}:{q['verdict']}"
                for q in (p.get("quality_results") or [])[:2]
            ) or "-"
            flags = ", ".join(str(x) for x in (p.get("risk_flags") or [])) or "-"
            lines.append(
                f"| `{p.get('campaign_id')}` / `{p.get('publication_id')}` | `{p.get('stage')}` | "
                f"r{p.get('summary_revision')} | `{p.get('technical_gate')}` | {qrs} | {comps} | {flags} |"
            )
    else:
        lines.append("- `[待接入]` 本周期尚未传入 `tuning-evidence-publication/v2` JSON 摘要。")

    lines.extend(
        [
            "",
            "## 2. 调优技术（机理、可复用沉淀与口径校正）",
            "",
            "- **本周验证/证伪的技术假设**：`[待人工补充：TP vs DP+EP / P-D 分离 / KV 前缀命中 / 量化 / H1-H6 退化归因]`",
            "- **可跨模型复用的方法论与默认配置沉淀**：`[待人工补充]`",
            "- **口径校正（防止假收益/假失败）**：`[待人工补充]`",
            "",
            "## 3. 平台建设（按技术杠杆聚合）",
            "",
        ]
    )

    releases = gh.get("releases") or []
    if releases:
        rel_str = ", ".join(f"`{r.get('tag')}`" for r in releases)
        lines.append(f"- **本周发布版本** `[GitHub]`：{rel_str}")
        lines.append("")

    prs_by_cat = gh.get("prs_by_category") or {}
    if prs_by_cat:
        for cat_key, label in _CATEGORY_LABELS.items():
            rows = prs_by_cat.get(cat_key) or []
            if not rows:
                continue
            lines.append(f"### {label}（{len(rows)}）")
            lines.append("")
            for pr in rows:
                lines.append(f"- PR #{pr.get('number')}: {pr.get('title')} `[GitHub]`")
            lines.append("")
    else:
        lines.append("- `[待接入]` 本周期无 GitHub 合并 PR 数据。")
        lines.append("")

    open_issues = gh.get("open_issues") or []
    if open_issues:
        lines.append("### 高影响在途债务（Open Issues）")
        lines.append("")
        for iss in open_issues[:10]:
            lines.append(f"- Issue #{iss.get('number')}: {iss.get('title')} `[GitHub]`")
        lines.append("")

    lines.extend(
        [
            "## 4. 智算资源产出能力与线上运行态势",
            "",
            "### 4.1 智算资源产出能力（Compute Productivity）",
            "",
            f"- **观测算力规模（仅限本周导出覆盖，非整池总量）** `[导出快照实测]`：节点 `{comp.get('observed_node_count', 0)}` / "
            f"卡 `{comp.get('observed_total_cards', 0)}` / HBM `{comp.get('observed_total_hbm_gib')}` GiB · "
            f"厂商 `{exp.get('vendors_seen') or {}}` · 模型 `{exp.get('models_seen') or []}`",
            f"- **吞吐与单卡产出**：实例峰值 `{comp.get('peak_throughput_tok_s')}` tok/s · "
            f"单卡峰值 `{comp.get('peak_tok_s_per_card')}` tok/s/card · "
            f"单卡 Goodput `{comp.get('peak_goodput_tok_s_per_card')}` tok/s/card · "
            f"SLO 拐点并发 `{comp.get('best_slo_knee_concurrency')}`",
            f"- **资源水位与卡时消耗**：平均 HBM 峰值 `{comp.get('avg_hbm_peak_pct')}`% · "
            f"平均前缀缓存命中 `{comp.get('avg_cache_hit_rate')}` · "
            f"实测压测卡时 `{comp.get('bench_card_hours_measured')}` card·h（样本 `n={comp.get('bench_card_hours_run_count', 0)}`）",
            "- **整池供给基数与日/周 Token 产出上限**：`[待接入：在线总卡数 / 目标利用率 η；参考公式 online_cards * goodput_tok_s_per_card * 86400 * η]`",
            "- **调优单位算力收益 & 空转/故障损耗**：`[待人工补充：每卡 tok/s 提升倍率、空转/重跑损耗卡时占比]`",
            "",
            "### 4.2 线上执行健康度与异常分布",
            "",
            f"- **导出快照覆盖** `[导出快照实测]`：归档 `{len(exp.get('archives') or [])}` 个，"
            f"Run `{exp.get('run_count', 0)}` 条（含环境快照 `{exp.get('env_snapshot_coverage', 0)}` 条）",
            f"- **来源分布（本机 / 导入）**：`{exp.get('origin_counts') or {}}`",
            f"- **引擎与模式分布**：engine `{exp.get('engine_counts') or {}}` · load_mode `{exp.get('load_mode_counts') or {}}`",
            f"- **执行状态与门禁**：status `{exp.get('status_counts') or {}}` · gate `{exp.get('gate_verdict_counts') or {}}`",
            f"- **Top 错误码**：`{exp.get('top_error_codes') or []}`",
        ]
    )
    if cp.get("enabled"):
        lines.append(
            f"- **本机控制面补充** `[本机控制面]`：nodes `{cp.get('nodes_summary')}` · "
            f"studies `{cp.get('studies_summary')}` · obs `{cp.get('observability_summary')}`"
        )
    cycle = gh.get("issue_to_pr_cycle_hours") or {}
    lines.extend(
        [
            "",
            "### 4.3 平台工程支撑效率（辅助指标）",
            "",
            f"- **有效封板修订数** `[证据仓封板]`：`{pub.get('publication_count', 0)}`",
            f"- **Issue → PR 闭环周期** `[GitHub]`：median `{cycle.get('median')}` h · "
            f"p90 `{cycle.get('p90')}` h（样本 `n={cycle.get('sample_count', 0)}`）",
            "",
            "## 5. 下周重点与需 CTO 决策项",
            "",
            "- **调优实验队列**：`[待人工补充：模型 / 硬件 / 验证假设]`",
            "- **平台关键里程碑**：`[待人工补充]`",
            "- **需拍板事项**：`[待人工裁决]`",
            "",
        ]
    )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Collect sanitized facts for InferBench CTO weekly reports.")
    p.add_argument("--week", default=None, help="ISO week code in UTC+8, e.g. 2026-W52")
    p.add_argument("--since", default=None, help="Explicit inclusive ISO start timestamp (when --week omitted)")
    p.add_argument("--until", default=None, help="Explicit exclusive ISO end timestamp (when --week omitted)")
    p.add_argument("--export-tar", action="append", type=Path, default=[], help="inferbench.export.v1 .tar.gz path")
    p.add_argument(
        "--publication",
        action="append",
        type=Path,
        default=[],
        help="tuning-evidence-publication/v2 JSON file or directory",
    )
    p.add_argument("--github-source", choices=("gh", "json", "none"), default="gh")
    p.add_argument("--github-dir", type=Path, default=None, help="Dir with prs.json/issues.json/releases.json")
    p.add_argument("--github-repo", default=None, help="Optional OWNER/REPO passed to gh")
    p.add_argument("--github-limit", type=int, default=200, help="Max PRs/Issues to fetch from gh")
    p.add_argument("--local-control-url", default="", help="Optional local Control Plane base URL (read-only)")
    p.add_argument("--token-env", default="INFERBENCH_TOKEN", help="Env var holding Control Plane token")
    p.add_argument("--out-facts", type=Path, required=True, help="Output path for sanitized facts.json")
    p.add_argument("--out-skeleton", type=Path, default=None, help="Optional output path for Markdown skeleton")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    week_code, start_utc, end_utc = resolve_week_window(
        week=args.week,
        since=args.since,
        until=args.until,
    )

    exports_summary = (
        parse_export_archives(args.export_tar, start_utc=start_utc, end_utc=end_utc)
        if args.export_tar
        else {
            "source_tag": "导出快照实测",
            "archives": [],
            "experiment_count": 0,
            "run_count": 0,
            "skipped_out_of_window": 0,
            "success_rate": None,
            "status_counts": {},
            "origin_counts": {},
            "engine_counts": {},
            "load_mode_counts": {},
            "gate_verdict_counts": {},
            "top_error_codes": [],
            "models_seen": [],
            "vendors_seen": {},
            "env_snapshot_coverage": 0,
            "compute_output": {
                "pool_scope": "observed_in_exports",
                "observed_node_count": 0,
                "observed_total_cards": 0,
                "observed_total_hbm_gib": None,
                "bench_card_hours_measured": None,
                "bench_card_hours_run_count": 0,
                "peak_throughput_tok_s": None,
                "peak_tok_s_per_card": None,
                "peak_goodput_tok_s_per_card": None,
                "best_slo_knee_concurrency": None,
                "avg_hbm_peak_pct": None,
                "avg_cache_hit_rate": None,
                "pool_daily_token_formula": "online_cards * measured_goodput_tok_s_per_card * 86400 * target_utilization",
            },
            "runs": [],
            "warnings": [],
        }
    )

    pub_summary = (
        parse_publication_v2(args.publication, week_code=week_code)
        if args.publication
        else {
            "source_tag": "证据仓封板",
            "publication_count": 0,
            "skipped_other_week": 0,
            "gate_counts": {},
            "quality_verdict_counts": {},
            "publications": [],
            "errors": [],
        }
    )

    prs, issues, releases = _load_github_inputs(
        source=args.github_source,
        github_dir=args.github_dir,
        repo=args.github_repo,
        limit=max(1, int(args.github_limit)),
    )
    gh_summary = summarize_github_activity(
        prs=prs,
        issues=issues,
        releases=releases,
        start_utc=start_utc,
        end_utc=end_utc,
    )

    local_cp = (
        _collect_local_control(args.local_control_url, args.token_env)
        if args.local_control_url.strip()
        else {"source_tag": "本机控制面", "enabled": False, "errors": []}
    )

    facts: dict[str, Any] = sanitize_value(
        {
            "schema_version": FACTS_SCHEMA_VERSION,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "week_code": week_code,
            "window": {
                "start_utc": start_utc.isoformat(timespec="seconds"),
                "end_utc": end_utc.isoformat(timespec="seconds"),
            },
            "exports": exports_summary,
            "publications": pub_summary,
            "github": gh_summary,
            "local_control": local_cp,
        }
    )

    leaks = scan_for_leaks(facts)
    if leaks:
        print(f"ERROR: fail-closed leak scan triggered: {leaks[:8]}", file=sys.stderr)
        return 2

    path_warnings = find_local_paths(facts)
    if path_warnings:
        facts["path_warnings"] = path_warnings[:20]
        print(f"WARN: local path literals detected ({len(path_warnings)}): {path_warnings[:5]}", file=sys.stderr)

    args.out_facts.parent.mkdir(parents=True, exist_ok=True)
    args.out_facts.write_text(json.dumps(facts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.out_skeleton:
        skeleton = render_markdown_skeleton(facts)
        args.out_skeleton.parent.mkdir(parents=True, exist_ok=True)
        args.out_skeleton.write_text(skeleton, encoding="utf-8")

    print(
        json.dumps(
            {
                "ok": True,
                "week_code": week_code,
                "out_facts": str(args.out_facts),
                "out_skeleton": str(args.out_skeleton) if args.out_skeleton else None,
                "export_runs": exports_summary["run_count"],
                "publications": pub_summary["publication_count"],
                "publication_errors": len(pub_summary["errors"]),
                "merged_prs": gh_summary["merged_pr_count"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
