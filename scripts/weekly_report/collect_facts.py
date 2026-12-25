#!/usr/bin/env python3
"""Collect sanitized facts and render offline self-contained HTML5 weekly reports.

Zero third-party dependencies (pure Python 3.12 stdlib). Strictly requires inferbench.mirror.v2
with no backward compatibility. Never connects to external PostgreSQL or reads quarantine/.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Support direct execution (`python3 scripts/weekly_report/collect_facts.py`).
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from weekly_report import FACTS_SCHEMA_VERSION  # type: ignore[import-not-found]
    from weekly_report.archive_parser import (  # type: ignore[import-not-found]
        empty_mirrors_summary,
        parse_mirror_archives,
    )
    from weekly_report.html_renderer import render_html_report  # type: ignore[import-not-found]
    from weekly_report.redaction import (  # type: ignore[import-not-found]
        find_local_paths,
        opt_float,
        opt_int,
        resolve_week_window,
        sanitize_value,
        scan_for_leaks,
    )
    from weekly_report.sources import (  # type: ignore[import-not-found]
        collect_local_control,
        load_github_inputs,
        load_history_facts,
        parse_publication_v2,
        summarize_github_activity,
    )
else:
    from . import FACTS_SCHEMA_VERSION
    from .archive_parser import empty_mirrors_summary, parse_mirror_archives
    from .html_renderer import render_html_report
    from .redaction import (
        find_local_paths,
        opt_float,
        opt_int,
        resolve_week_window,
        sanitize_value,
        scan_for_leaks,
    )
    from .sources import (
        collect_local_control,
        load_github_inputs,
        load_history_facts,
        parse_publication_v2,
        summarize_github_activity,
    )


def _float_delta(curr: Any, prev: Any, digits: int = 2) -> float | None:
    c = opt_float(curr)
    p = opt_float(prev)
    if c is None or p is None:
        return None
    return round(c - p, digits)


def _int_delta(curr: Any, prev: Any) -> int | None:
    c = opt_int(curr)
    p = opt_int(prev)
    if c is None or p is None:
        return None
    return c - p


def compute_wow_delta(current_facts: Mapping[str, Any], previous_facts: Mapping[str, Any]) -> dict[str, Any]:
    """Compute week-over-week deltas; preserve None whenever either side is missing."""
    cm = current_facts.get("mirrors") or {}
    pm = previous_facts.get("mirrors") or {}
    cc = cm.get("compute_output") or {}
    pc = pm.get("compute_output") or {}
    cp = current_facts.get("publications") or {}
    pp = previous_facts.get("publications") or {}
    cg = current_facts.get("github") or {}
    pg = previous_facts.get("github") or {}
    return {
        "previous_week_code": previous_facts.get("week_code"),
        "peak_tok_s_per_card_delta": _float_delta(cc.get("peak_tok_s_per_card"), pc.get("peak_tok_s_per_card")),
        "peak_goodput_tok_s_per_card_delta": _float_delta(
            cc.get("peak_goodput_tok_s_per_card"), pc.get("peak_goodput_tok_s_per_card")
        ),
        "avg_hbm_peak_pct_delta": _float_delta(cc.get("avg_hbm_peak_pct"), pc.get("avg_hbm_peak_pct")),
        "avg_cache_hit_rate_delta": _float_delta(cc.get("avg_cache_hit_rate"), pc.get("avg_cache_hit_rate"), digits=4),
        "success_rate_delta": _float_delta(cm.get("success_rate"), pm.get("success_rate"), digits=4),
        "run_count_delta": _int_delta(cm.get("run_count"), pm.get("run_count")),
        "publication_count_delta": _int_delta(cp.get("publication_count"), pp.get("publication_count")),
        "merged_pr_count_delta": _int_delta(cg.get("merged_pr_count"), pg.get("merged_pr_count")),
    }


def _load_narrative(path: Path | None) -> tuple[dict[str, Any] | None, list[str]]:
    if not path:
        return None, []
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError("--narrative must contain a JSON object")
    leaks = scan_for_leaks(raw, "narrative")
    if leaks:
        return None, leaks
    return sanitize_value(dict(raw)), []


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Collect sanitized facts and render offline HTML weekly reports (inferbench.mirror.v2)."
    )
    p.add_argument("--week", default=None, help="ISO week code in UTC+8, e.g. 2026-W52")
    p.add_argument("--since", default=None, help="Explicit inclusive ISO start timestamp (when --week omitted)")
    p.add_argument("--until", default=None, help="Explicit exclusive ISO end timestamp (when --week omitted)")
    p.add_argument(
        "--mirror-tar",
        dest="mirror_tar",
        action="append",
        type=Path,
        default=[],
        help="inferbench.mirror.v2 .tar.gz path (repeatable)",
    )
    p.add_argument(
        "--no-verify-hashes",
        action="store_true",
        help="Skip manifest.json SHA-256 / header_sha256 verification (not recommended)",
    )
    p.add_argument(
        "--publication",
        action="append",
        type=Path,
        default=[],
        help="tuning-evidence-publication/v2 JSON file or directory",
    )
    p.add_argument(
        "--history-facts",
        dest="history_facts",
        action="append",
        type=Path,
        default=[],
        help="Prior weekly_facts.v2 JSON file or directory for multi-week trends and WoW deltas",
    )
    p.add_argument(
        "--in-facts",
        dest="in_facts",
        type=Path,
        default=None,
        help="Render-only mode: load an existing sanitized facts.json instead of re-collecting sources",
    )
    p.add_argument(
        "--narrative",
        type=Path,
        default=None,
        help="Optional JSON file with curated key_judgments, blockers, tuning_insights, next_week, decisions",
    )
    p.add_argument("--github-source", choices=("gh", "json", "none"), default="gh")
    p.add_argument("--github-dir", type=Path, default=None, help="Dir with prs.json/issues.json/releases.json")
    p.add_argument("--github-repo", default=None, help="Optional OWNER/REPO passed to gh")
    p.add_argument("--github-limit", type=int, default=200, help="Max PRs/Issues to fetch from gh")
    p.add_argument("--local-control-url", default="", help="Optional local v2.0 Control Plane base URL (read-only)")
    p.add_argument("--token-env", default="INFERBENCH_TOKEN", help="Env var holding Control Plane personal token")
    p.add_argument("--mirror-batch-id", default="", help="Optional imported mirror batch_id on local Control Plane")
    p.add_argument("--compare-left", default="", help="Optional left mirror batch_id for /v1/mirrors/compare")
    p.add_argument("--compare-right", default="", help="Optional right mirror batch_id for /v1/mirrors/compare")
    p.add_argument("--out-facts", type=Path, default=None, help="Output path for sanitized facts.json")
    p.add_argument("--out-html", type=Path, default=None, help="Output path for self-contained HTML5 report")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.in_facts is None and args.out_facts is None:
        print("ERROR: --out-facts is required unless --in-facts is provided", file=sys.stderr)
        return 2

    if args.in_facts is not None:
        raw_facts = json.loads(args.in_facts.read_text(encoding="utf-8"))
        if not isinstance(raw_facts, Mapping) or raw_facts.get("schema_version") != FACTS_SCHEMA_VERSION:
            raise ValueError(f"--in-facts must contain a {FACTS_SCHEMA_VERSION} JSON object")
        facts: dict[str, Any] = sanitize_value(dict(raw_facts))
        if args.history_facts:
            history_series, prev_raw = load_history_facts(args.history_facts, current_facts=facts)
            facts["history_series"] = history_series
            if prev_raw is not None:
                facts["delta_vs_previous"] = compute_wow_delta(facts, prev_raw)
        elif not isinstance(facts.get("history_series"), list) or not facts["history_series"]:
            history_series, _ = load_history_facts([], current_facts=facts)
            facts["history_series"] = history_series
        week_code = str(facts.get("week_code") or "")
        mirrors_summary = facts.get("mirrors") if isinstance(facts.get("mirrors"), Mapping) else empty_mirrors_summary()
        pub_summary = facts.get("publications") if isinstance(facts.get("publications"), Mapping) else {"publication_count": 0, "errors": []}
        gh_summary = facts.get("github") if isinstance(facts.get("github"), Mapping) else {"merged_pr_count": 0}
    else:
        week_code, start_utc, end_utc = resolve_week_window(
            week=args.week,
            since=args.since,
            until=args.until,
        )
        mirrors_summary = (
            parse_mirror_archives(
                args.mirror_tar,
                start_utc=start_utc,
                end_utc=end_utc,
                verify_hashes=not args.no_verify_hashes,
            )
            if args.mirror_tar
            else empty_mirrors_summary()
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
        prs, issues, releases = load_github_inputs(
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
            collect_local_control(
                args.local_control_url,
                args.token_env,
                mirror_batch_id=args.mirror_batch_id.strip() or None,
                compare_left=args.compare_left.strip() or None,
                compare_right=args.compare_right.strip() or None,
            )
            if args.local_control_url.strip()
            else {"source_tag": "本机控制面", "enabled": False, "errors": []}
        )
        facts = sanitize_value(
            {
                "schema_version": FACTS_SCHEMA_VERSION,
                "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "week_code": week_code,
                "window": {
                    "start_utc": start_utc.isoformat(timespec="seconds"),
                    "end_utc": end_utc.isoformat(timespec="seconds"),
                },
                "mirrors": mirrors_summary,
                "publications": pub_summary,
                "github": gh_summary,
                "local_control": local_cp,
            }
        )
        history_series, prev_raw = load_history_facts(args.history_facts, current_facts=facts)
        facts["history_series"] = history_series
        if prev_raw is not None:
            facts["delta_vs_previous"] = compute_wow_delta(facts, prev_raw)

    narrative_clean, narrative_leaks = _load_narrative(args.narrative)
    if narrative_leaks:
        print(f"ERROR: fail-closed leak scan triggered in narrative: {narrative_leaks[:8]}", file=sys.stderr)
        return 2

    leaks = scan_for_leaks(facts)
    if leaks:
        print(f"ERROR: fail-closed leak scan triggered: {leaks[:8]}", file=sys.stderr)
        return 2

    path_warnings = find_local_paths(facts)
    if path_warnings:
        facts["path_warnings"] = path_warnings[:20]
        print(f"WARN: local path literals detected ({len(path_warnings)}): {path_warnings[:5]}", file=sys.stderr)

    if args.out_facts is not None:
        args.out_facts.parent.mkdir(parents=True, exist_ok=True)
        args.out_facts.write_text(json.dumps(facts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.out_html is not None:
        html_doc = render_html_report(facts, narrative=narrative_clean)
        args.out_html.parent.mkdir(parents=True, exist_ok=True)
        args.out_html.write_text(html_doc, encoding="utf-8")

    studies_obj = mirrors_summary.get("studies") if isinstance(mirrors_summary.get("studies"), Mapping) else {}
    inst_obj = mirrors_summary.get("instance_metrics") if isinstance(mirrors_summary.get("instance_metrics"), Mapping) else {}
    print(
        json.dumps(
            {
                "ok": True,
                "schema_version": FACTS_SCHEMA_VERSION,
                "week_code": week_code,
                "out_facts": str(args.out_facts) if args.out_facts else None,
                "out_html": str(args.out_html) if args.out_html else None,
                "history_weeks": len(facts.get("history_series") or []),
                "archives": len(mirrors_summary.get("archives") or []),
                "mirror_runs": mirrors_summary.get("run_count", 0),
                "studies": studies_obj.get("study_count", 0),
                "instances": inst_obj.get("instance_count", 0),
                "publications": pub_summary.get("publication_count", 0),
                "publication_errors": len(pub_summary.get("errors") or []),
                "merged_prs": gh_summary.get("merged_pr_count", 0),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
