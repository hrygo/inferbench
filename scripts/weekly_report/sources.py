"""Non-archive read-only sources: publication/v2 JSON, GitHub activity, and v2 Control API."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import FACTS_SCHEMA_VERSION, PUBLICATION_CONTRACT_VERSION, PUBLICATION_MAX_BYTES
from .redaction import find_local_paths, in_window, opt_float, opt_int, parse_iso_dt, sanitize_value, scan_for_leaks

_WEEK_CODE_RE = re.compile(r"^(\d{4})-W(0[1-9]|[1-4]\d|5[0-3])$")

_CATEGORY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "eval_fidelity",
        re.compile(
            r"(?i)\b(?:mece|catalog|atom(?:s|ic)?|profile|preset|embedding|rerank|"
            r"multi[-_]?lora|conversation[-_]?replay|dual[-_]?stream|gamma[-_]?burst|"
            r"json[-_]?schema|native[-_]?tools|benchmark[-_]?dataset|500|intel)\b"
        ),
    ),
    (
        "credibility_bugfix",
        re.compile(
            r"(?i)(?:^fix\b|^bug\b|\b(?:parity|kl|slo|warmup|tokenizer|stop[-_]?attribution|"
            r"error[-_]?envelope|retract(?:ed|ion)|hbm[-_]?gate|metrics?[-_]?naming|"
            r"null[-_]?telemetry|cache[-_]?hit|abort[-_]?reason|mis[-_]?select|redaction)\b)"
        ),
    ),
    (
        "orchestration_ops",
        re.compile(
            r"(?i)\b(?:execution[-_]?policy|orchestrat(?:ion|or)|study|ota|upgrade|installer|"
            r"deploy|k8s|docker|mirror|export|import|snapshot|topology|observability|telemetry|"
            r"refactor|ssot|dry|solid|bootstrap|fleet|rbac|auth|token|web[-_]?ui|skills?)\b"
        ),
    ),
    (
        "docs_assets",
        re.compile(r"(?i)(?:^docs?\b|readme|baseline|plan|runbook|promo|svg|changelog|design)"),
    ),
)

_ISSUE_REF_RE = re.compile(r"(?:(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)|\(#(\d+)\)|#(\d+))", re.IGNORECASE)


def _iter_publication_files(inputs: Sequence[Path]) -> list[Path]:
    files: list[Path] = []
    for p in inputs:
        if p.is_dir():
            files.extend(sorted(p.rglob("*.json")))
        elif p.is_file():
            files.append(p)
        else:
            raise FileNotFoundError(f"Publication path not found: {p}")
    return files


def parse_publication_v2(inputs: Sequence[Path], *, week_code: str | None = None) -> dict[str, Any]:
    """Read and validate tuning-evidence-publication/v2 JSON files (never quarantine/)."""
    items: list[dict[str, Any]] = []
    gate_counts: Counter[str] = Counter()
    quality_counts: Counter[str] = Counter()
    skipped_other_week = 0
    errors: list[str] = []

    for fpath in _iter_publication_files(inputs):
        if "quarantine" in fpath.parts:
            errors.append(f"FORBIDDEN_QUARANTINE_INPUT:{fpath.name}")
            continue
        raw = fpath.read_bytes()
        if len(raw) > PUBLICATION_MAX_BYTES:
            errors.append(f"OVERSIZE_PUBLICATION:{fpath.name}:{len(raw)}")
            continue
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append(f"INVALID_JSON:{fpath.name}:{exc}")
            continue
        if not isinstance(doc, Mapping) or doc.get("contract_version") != PUBLICATION_CONTRACT_VERSION:
            errors.append(f"UNSUPPORTED_CONTRACT:{fpath.name}")
            continue
        leaks = scan_for_leaks(doc, fpath.name)
        if leaks:
            errors.append(f"SENSITIVE_MATERIAL:{fpath.name}:{leaks[0]}")
            continue
        local_paths = find_local_paths(doc, fpath.name)
        if local_paths:
            errors.append(f"LOCAL_PATH_FORBIDDEN:{fpath.name}:{local_paths[0]}")
            continue
        doc_week = str(doc.get("week_code") or "")
        if week_code and doc_week and doc_week != week_code:
            skipped_other_week += 1
            continue

        gate = str(doc.get("technical_gate") or "INCONCLUSIVE").upper()
        gate_counts[gate] += 1
        q_results = []
        for q in doc.get("quality_results") or []:
            if not isinstance(q, Mapping):
                continue
            verdict = str(q.get("verdict") or "INCONCLUSIVE").upper()
            quality_counts[verdict] += 1
            q_results.append(
                {
                    "suite_code": str(q.get("suite_code") or ""),
                    "pass_rate": q.get("pass_rate"),
                    "passed_count": q.get("passed_count"),
                    "total_count": q.get("total_count"),
                    "verdict": verdict,
                }
            )
        comps = []
        for c in doc.get("comparisons") or []:
            if not isinstance(c, Mapping):
                continue
            comps.append(
                {
                    "metric_code": str(c.get("metric_code") or ""),
                    "scenario_key": str(c.get("scenario_key") or ""),
                    "unit": str(c.get("unit") or ""),
                    "baseline": c.get("baseline"),
                    "candidate": c.get("candidate"),
                    "delta_pct": c.get("delta_pct"),
                    "baseline_n": c.get("baseline_n"),
                    "candidate_n": c.get("candidate_n"),
                    "reliability": str(c.get("reliability") or ""),
                }
            )
        items.append(
            sanitize_value(
                {
                    "publication_id": str(doc.get("publication_id") or ""),
                    "campaign_id": str(doc.get("campaign_id") or ""),
                    "week_code": doc_week,
                    "stage": str(doc.get("stage") or ""),
                    "summary_revision": doc.get("summary_revision"),
                    "supersedes_summary_sha256": doc.get("supersedes_summary_sha256"),
                    "baseline_spec": dict(doc.get("baseline_spec_summary") or {}),
                    "candidate_spec": dict(doc.get("candidate_spec_summary") or {}),
                    "technical_gate": gate,
                    "risk_flags": list(doc.get("risk_flags") or []),
                    "comparisons": comps,
                    "quality_results": q_results,
                    "document_sha256": str(doc.get("document_sha256") or ""),
                }
            )
        )

    return {
        "source_tag": "证据仓封板",
        "publication_count": len(items),
        "skipped_other_week": skipped_other_week,
        "gate_counts": dict(sorted(gate_counts.items())),
        "quality_verdict_counts": dict(sorted(quality_counts.items())),
        "publications": items,
        "errors": errors,
    }


def classify_change(title: str, labels: Iterable[str] = ()) -> str:
    """Assign a single CTO-facing engineering dimension to a PR or Issue."""
    text = f"{title} {' '.join(str(x) for x in labels)}"
    for category, pattern in _CATEGORY_RULES:
        if pattern.search(text):
            return category
    return "other"


def _extract_linked_issue_numbers(title: str, body: str = "") -> list[int]:
    nums: set[int] = set()
    for match in _ISSUE_REF_RE.finditer(f"{title}\n{body}"):
        for grp in match.groups():
            if grp:
                nums.add(int(grp))
    return sorted(nums)


def _percentile(sorted_vals: Sequence[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    rank = (len(sorted_vals) - 1) * pct
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(sorted_vals[lo], 2)
    return round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (rank - lo), 2)


def _normalize_labels(raw_labels: Any) -> list[str]:
    if not isinstance(raw_labels, list):
        return []
    out: list[str] = []
    for item in raw_labels:
        if isinstance(item, Mapping) and item.get("name"):
            out.append(str(item["name"]))
        elif isinstance(item, str) and item:
            out.append(item)
    return out


def summarize_github_activity(
    *,
    prs: Sequence[Mapping[str, Any]],
    issues: Sequence[Mapping[str, Any]],
    releases: Sequence[Mapping[str, Any]],
    start_utc: datetime,
    end_utc: datetime,
) -> dict[str, Any]:
    """Filter GitHub records to [start_utc, end_utc) and compute CTO engineering metrics."""
    issue_created_map: dict[int, datetime] = {}
    issues_opened: list[dict[str, Any]] = []
    issues_closed: list[dict[str, Any]] = []
    issues_open_backlog: list[dict[str, Any]] = []

    for iss in issues:
        num = iss.get("number")
        title = str(iss.get("title") or "")
        labels = _normalize_labels(iss.get("labels"))
        state = str(iss.get("state") or "").upper()
        created_at = iss.get("createdAt")
        closed_at = iss.get("closedAt")
        if isinstance(num, int):
            cdt = parse_iso_dt(str(created_at) if created_at else None)
            if cdt:
                issue_created_map[num] = cdt.astimezone(timezone.utc)
        rec = sanitize_value(
            {
                "number": num,
                "title": title,
                "state": state,
                "labels": labels,
                "category": classify_change(title, labels),
                "created_at": str(created_at or ""),
                "closed_at": str(closed_at or ""),
            }
        )
        if in_window(str(created_at) if created_at else None, start_utc, end_utc):
            issues_opened.append(rec)
        if state == "CLOSED" and in_window(str(closed_at) if closed_at else None, start_utc, end_utc):
            issues_closed.append(rec)
        if state == "OPEN":
            issues_open_backlog.append(rec)

    merged_prs: list[dict[str, Any]] = []
    open_prs: list[dict[str, Any]] = []
    pr_by_category: dict[str, list[dict[str, Any]]] = defaultdict(list)
    cycle_hours: list[float] = []

    for pr in prs:
        num = pr.get("number")
        title = str(pr.get("title") or "")
        body = str(pr.get("body") or "")
        labels = _normalize_labels(pr.get("labels"))
        state = str(pr.get("state") or "").upper()
        merged_at = pr.get("mergedAt")
        category = classify_change(title, labels)
        linked = _extract_linked_issue_numbers(title, body)
        rec = sanitize_value(
            {
                "number": num,
                "title": title,
                "state": state,
                "labels": labels,
                "category": category,
                "merged_at": str(merged_at or ""),
                "linked_issues": linked,
            }
        )
        if state == "MERGED" and in_window(str(merged_at) if merged_at else None, start_utc, end_utc):
            merged_prs.append(rec)
            pr_by_category[category].append(rec)
            mdt = parse_iso_dt(str(merged_at))
            if mdt:
                mdt_utc = mdt.astimezone(timezone.utc)
                for iss_num in linked:
                    cdt = issue_created_map.get(iss_num)
                    if cdt and mdt_utc >= cdt:
                        cycle_hours.append((mdt_utc - cdt).total_seconds() / 3600.0)
                        break
        elif state == "OPEN":
            open_prs.append(rec)

    cycle_hours.sort()
    window_releases = []
    for rel in releases:
        pub_at = rel.get("publishedAt")
        if in_window(str(pub_at) if pub_at else None, start_utc, end_utc):
            window_releases.append(
                sanitize_value(
                    {
                        "tag": str(rel.get("tagName") or ""),
                        "name": str(rel.get("name") or ""),
                        "published_at": str(pub_at or ""),
                    }
                )
            )

    return {
        "source_tag": "GitHub",
        "merged_pr_count": len(merged_prs),
        "open_pr_count": len(open_prs),
        "issues_opened_count": len(issues_opened),
        "issues_closed_count": len(issues_closed),
        "open_issue_backlog_count": len(issues_open_backlog),
        "release_count": len(window_releases),
        "releases": window_releases,
        "pr_category_counts": {k: len(v) for k, v in sorted(pr_by_category.items())},
        "prs_by_category": {
            k: sorted(v, key=lambda x: x.get("number") or 0, reverse=True) for k, v in sorted(pr_by_category.items())
        },
        "open_prs": sorted(open_prs, key=lambda x: x.get("number") or 0, reverse=True),
        "open_issues": sorted(issues_open_backlog, key=lambda x: x.get("number") or 0, reverse=True),
        "issues_closed": sorted(issues_closed, key=lambda x: x.get("number") or 0, reverse=True),
        "issue_to_pr_cycle_hours": {
            "sample_count": len(cycle_hours),
            "median": _percentile(cycle_hours, 0.5),
            "p90": _percentile(cycle_hours, 0.9),
        },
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


def load_github_inputs(
    *,
    source: str,
    github_dir: Path | None,
    repo: str | None,
    limit: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Load PR/Issue/Release records from gh CLI, local JSON directory, or disabled mode."""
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


def _extract_list(payload: Any, *keys: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, Mapping)]
    if isinstance(payload, Mapping):
        for k in keys:
            val = payload.get(k)
            if isinstance(val, list):
                return [r for r in val if isinstance(r, Mapping)]
    return []


def collect_local_control(
    base_url: str,
    token_env: str,
    *,
    mirror_batch_id: str | None = None,
    compare_left: str | None = None,
    compare_right: str | None = None,
) -> dict[str, Any]:
    """Read-only snapshot from an optional local InferBench v2.0 Control Plane (and /v1/mirrors/*)."""
    root = base_url.rstrip("/")
    token = os.environ.get(token_env, "").strip() or None
    out: dict[str, Any] = {"source_tag": "本机控制面", "enabled": True, "errors": []}

    def _get(label: str, path: str) -> Any | None:
        try:
            return _http_get_json(f"{root}{path}", token)
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            out["errors"].append(f"{label}:{type(exc).__name__}")
            return None

    health = _get("health", "/v1/health")
    if isinstance(health, Mapping):
        out["health"] = sanitize_value(
            {
                "version": health.get("version"),
                "runtime_mode": health.get("runtime_mode"),
                "active_mirror_batch": health.get("active_mirror_batch"),
            }
        )

    nodes_payload = _get("nodes", "/v1/nodes")
    if nodes_payload is not None:
        items = _extract_list(nodes_payload, "nodes", "items")
        online = sum(1 for n in items if str(n.get("status") or "").lower() == "online")
        versions = dict(sorted(Counter(str(n.get("agent_version") or "") for n in items if n.get("agent_version")).items()))
        out["nodes_summary"] = sanitize_value({"total": len(items), "online": online, "agent_versions": versions})

    services_payload = _get("services", "/v1/services")
    if services_payload is not None:
        svc_items = _extract_list(services_payload, "services", "items")
        out["services_summary"] = sanitize_value({"total": len(svc_items)})

    studies_payload = _get("studies", "/v1/studies")
    if studies_payload is not None:
        st_items = _extract_list(studies_payload, "studies", "items")
        st_status = dict(sorted(Counter(str(s.get("status") or "UNKNOWN").upper() for s in st_items).items()))
        out["studies_summary"] = sanitize_value({"total": len(st_items), "status_counts": st_status})

    obs_payload = _get("observability", "/v1/observability/overview")
    if isinstance(obs_payload, Mapping):
        nc = obs_payload.get("node_counts") if isinstance(obs_payload.get("node_counts"), Mapping) else {}
        alerts = obs_payload.get("alerts_1h") if isinstance(obs_payload.get("alerts_1h"), Mapping) else {}
        active_runs = obs_payload.get("active_run_ids") if isinstance(obs_payload.get("active_run_ids"), list) else []
        out["observability_summary"] = sanitize_value(
            {
                "node_counts": dict(nc),
                "hbm_used_gib": obs_payload.get("hbm_used_gib"),
                "hbm_total_gib": obs_payload.get("hbm_total_gib"),
                "hbm_peak_pct_max": obs_payload.get("hbm_peak_pct_max"),
                "card_util_avg_pct": obs_payload.get("card_util_avg_pct"),
                "engine_kv_cache_usage_pct_avg": obs_payload.get("engine_kv_cache_usage_pct_avg"),
                "active_run_count": len(active_runs),
                "alerts_1h": dict(alerts),
            }
        )

    if mirror_batch_id:
        bid = urllib.parse.quote(mirror_batch_id, safe="")
        mb: dict[str, Any] = {"batch_id": mirror_batch_id}
        ov = _get("mirror_overview", f"/v1/mirrors/batches/{bid}/overview")
        if isinstance(ov, Mapping):
            mb["overview"] = sanitize_value(ov.get("analysis_summary") or {})
        inst = _get("mirror_instances", f"/v1/mirrors/batches/{bid}/metrics/instances?page=1&page_size=200")
        if isinstance(inst, Mapping):
            mb["instance_count"] = inst.get("total") if inst.get("total") is not None else len(inst.get("items") or [])
        evs = _get("mirror_events", f"/v1/mirrors/batches/{bid}/events?limit=200")
        if isinstance(evs, Mapping):
            ev_items = evs.get("events") if isinstance(evs.get("events"), list) else []
            mb["event_severity_counts"] = dict(
                sorted(Counter(str(e.get("severity") or "info").lower() for e in ev_items if isinstance(e, Mapping)).items())
            )
        chgs = _get("mirror_topology_changes", f"/v1/mirrors/batches/{bid}/topology/changes?limit=200")
        if isinstance(chgs, Mapping):
            mb["topology_change_count"] = chgs.get("count")
        out["mirror_batch"] = sanitize_value(mb)

    if compare_left and compare_right:
        q = urllib.parse.urlencode({"left": compare_left, "right": compare_right})
        cmp_payload = _get("mirror_compare", f"/v1/mirrors/compare?{q}")
        if isinstance(cmp_payload, Mapping):
            out["mirror_compare"] = sanitize_value(
                {
                    "left_snapshot": (cmp_payload.get("left") or {}).get("snapshot_id"),
                    "right_snapshot": (cmp_payload.get("right") or {}).get("snapshot_id"),
                    "nodes_added": len(((cmp_payload.get("nodes") or {}).get("added") or [])),
                    "nodes_removed": len(((cmp_payload.get("nodes") or {}).get("removed") or [])),
                    "services_added": len(((cmp_payload.get("services") or {}).get("added") or [])),
                    "services_removed": len(((cmp_payload.get("services") or {}).get("removed") or [])),
                    "topology": cmp_payload.get("topology") or {},
                }
            )
    return out


def _week_sort_key(week_code: str) -> tuple[int, int]:
    m = _WEEK_CODE_RE.fullmatch(week_code.strip())
    if not m:
        raise ValueError(f"Invalid week_code {week_code!r}; expected YYYY-Www")
    return int(m.group(1)), int(m.group(2))


def extract_week_trend_point(facts: Mapping[str, Any]) -> dict[str, Any]:
    """Extract a compact sanitized multi-week trend point from a weekly_facts.v2 object."""
    wk = str(facts.get("week_code") or "").strip()
    _week_sort_key(wk)
    mirrors = facts.get("mirrors") if isinstance(facts.get("mirrors"), Mapping) else {}
    comp = mirrors.get("compute_output") if isinstance(mirrors.get("compute_output"), Mapping) else {}
    inst = mirrors.get("instance_metrics") if isinstance(mirrors.get("instance_metrics"), Mapping) else {}
    rollup = mirrors.get("telemetry_rollup") if isinstance(mirrors.get("telemetry_rollup"), Mapping) else {}
    studies = mirrors.get("studies") if isinstance(mirrors.get("studies"), Mapping) else {}
    qa = mirrors.get("quality_anomaly_counts") if isinstance(mirrors.get("quality_anomaly_counts"), Mapping) else {}
    pub = facts.get("publications") if isinstance(facts.get("publications"), Mapping) else {}
    pub_gates = pub.get("gate_counts") if isinstance(pub.get("gate_counts"), Mapping) else {}
    gh = facts.get("github") if isinstance(facts.get("github"), Mapping) else {}
    pr_cats = gh.get("pr_category_counts") if isinstance(gh.get("pr_category_counts"), Mapping) else {}
    cycle = gh.get("issue_to_pr_cycle_hours") if isinstance(gh.get("issue_to_pr_cycle_hours"), Mapping) else {}

    run_count = opt_int(mirrors.get("run_count")) or 0
    anomaly_total: int | None = None
    if run_count > 0:
        anomaly_total = (
            (opt_int(qa.get("empty_content_count")) or 0)
            + (opt_int(qa.get("tag_leak_count")) or 0)
            + (opt_int(qa.get("finish_length_count")) or 0)
            + (opt_int(qa.get("ttft_gt_120s_count")) or 0)
        )

    hbm_max = opt_float(rollup.get("hbm_peak_pct_max"))
    if hbm_max is None:
        hbm_max = opt_float(inst.get("hbm_pct_peak_max"))
    retracted_total = opt_int(inst.get("retracted_delta_total"))
    if retracted_total is None:
        retracted_total = opt_int(rollup.get("retracted_delta_total"))

    return sanitize_value(
        {
            "week_code": wk,
            "peak_tok_s_per_card": opt_float(comp.get("peak_tok_s_per_card")),
            "peak_goodput_tok_s_per_card": opt_float(comp.get("peak_goodput_tok_s_per_card")),
            "avg_goodput_tok_s_per_card": opt_float(inst.get("exclusive_goodput_tok_s_per_gpu_avg")),
            "best_slo_knee_request_rate_rps": opt_float(comp.get("best_slo_knee_request_rate_rps")),
            "best_slo_knee_goodput_rps": opt_float(comp.get("best_slo_knee_goodput_rps")),
            "avg_hbm_peak_pct": opt_float(comp.get("avg_hbm_peak_pct")),
            "hbm_peak_pct_max": hbm_max,
            "kv_cache_pct_max": opt_float(rollup.get("kv_cache_pct_max"))
            if opt_float(rollup.get("kv_cache_pct_max")) is not None
            else opt_float(inst.get("kv_cache_pct_peak_max")),
            "card_util_avg_pct": opt_float(rollup.get("card_util_avg_pct_avg")),
            "avg_cache_hit_rate": opt_float(comp.get("avg_cache_hit_rate")),
            "avg_spec_accept_rate": opt_float(comp.get("avg_spec_accept_rate")),
            "pool_node_count": opt_int(comp.get("pool_node_count")),
            "pool_online_nodes": opt_int(comp.get("pool_online_nodes")),
            "pool_total_cards": opt_int(comp.get("pool_total_cards")),
            "bench_card_hours_measured": opt_float(comp.get("bench_card_hours_measured")),
            "run_count": run_count,
            "success_rate": opt_float(mirrors.get("success_rate")),
            "retracted_delta_total": retracted_total,
            "quality_anomaly_total": anomaly_total,
            "publication_count": opt_int(pub.get("publication_count")) or 0,
            "publication_pass_count": opt_int(pub_gates.get("PASS")) or 0,
            "publication_warn_count": opt_int(pub_gates.get("WARN")) or 0,
            "study_count": opt_int(studies.get("study_count")) or 0,
            "merged_pr_count": opt_int(gh.get("merged_pr_count")) or 0,
            "pr_category_counts": {
                "eval_fidelity": opt_int(pr_cats.get("eval_fidelity")) or 0,
                "credibility_bugfix": opt_int(pr_cats.get("credibility_bugfix")) or 0,
                "orchestration_ops": opt_int(pr_cats.get("orchestration_ops")) or 0,
                "docs_assets": opt_int(pr_cats.get("docs_assets")) or 0,
                "other": opt_int(pr_cats.get("other")) or 0,
            },
            "issues_closed_count": opt_int(gh.get("issues_closed_count")) or 0,
            "issue_to_pr_median_hours": opt_float(cycle.get("median")),
        }
    )


def load_history_facts(
    inputs: Sequence[Path],
    *,
    current_facts: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], Mapping[str, Any] | None]:
    """Load strictly valid weekly_facts.v2 history JSON files, sorted and deduplicated by week_code."""
    current_week = str(current_facts.get("week_code") or "").strip()
    current_key = _week_sort_key(current_week)
    current_point = extract_week_trend_point(current_facts)
    if not inputs:
        return [current_point], None

    files: list[Path] = []
    for p in inputs:
        if p.is_dir():
            files.extend(sorted(p.glob("*.json")))
        elif p.is_file():
            files.append(p)
        else:
            raise FileNotFoundError(f"History facts path not found: {p}")

    by_week: dict[str, tuple[tuple[int, int], Mapping[str, Any], dict[str, Any]]] = {}
    for fp in files:
        raw = json.loads(fp.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError(f"History facts must be a JSON object: {fp.name}")
        if raw.get("schema_version") != FACTS_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported history facts schema in {fp.name}: {raw.get('schema_version')!r}; "
                f"expected {FACTS_SCHEMA_VERSION!r}"
            )
        wk = str(raw.get("week_code") or "").strip()
        wk_key = _week_sort_key(wk)
        if wk_key >= current_key:
            continue
        point = extract_week_trend_point(raw)
        by_week[wk] = (wk_key, raw, point)

    ordered = sorted(by_week.values(), key=lambda item: item[0])
    series = [item[2] for item in ordered] + [current_point]
    prev_raw = ordered[-1][1] if ordered else None
    return series, prev_raw
