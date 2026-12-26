"""Read-only parsers for export tar.gz bundles, publication-v2 JSON, and GitHub activity."""

from __future__ import annotations

import json
import math
import re
import tarfile
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from .redaction import find_local_paths, in_window, parse_iso_dt, sanitize_value, scan_for_leaks

PUBLICATION_CONTRACT_VERSION = "tuning-evidence-publication/v2"
PUBLICATION_MAX_BYTES = 16_384
MAX_TAR_MEMBERS = 50_000
MAX_JSON_MEMBER_BYTES = 32 * 1024 * 1024

_CATEGORY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "eval_fidelity",
        re.compile(
            r"(?i)\b(?:mece|catalog|atom(?:s|ic)?|profile|preset|embedding|rerank|"
            r"multi[-_]?lora|conversation[-_]?replay|dual[-_]?stream|gamma[-_]?burst|"
            r"json[-_]?schema|native[-_]?tools|benchmark[-_]?dataset)\b"
        ),
    ),
    (
        "credibility_bugfix",
        re.compile(
            r"(?i)(?:^fix\b|^bug\b|\b(?:parity|kl|slo|warmup|tokenizer|stop[-_]?attribution|"
            r"error[-_]?envelope|retract(?:ed|ion)|hbm[-_]?gate|metrics?[-_]?naming|"
            r"null[-_]?telemetry|cache[-_]?hit|abort[-_]?reason|mis[-_]?select)\b)"
        ),
    ),
    (
        "orchestration_ops",
        re.compile(
            r"(?i)\b(?:execution[-_]?policy|orchestrat(?:ion|or)|study|ota|upgrade|installer|"
            r"deploy|k8s|docker|export|import|snapshot|topology|observability|telemetry|"
            r"refactor|ssot|dry|solid|bootstrap|fleet|rbac|auth|token|web[-_]?ui)\b"
        ),
    ),
    (
        "docs_assets",
        re.compile(r"(?i)(?:^docs?\b|readme|baseline|plan|runbook|promo|svg|changelog|design)"),
    ),
)

_ISSUE_REF_RE = re.compile(r"(?:(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)|\(#(\d+)\)|#(\d+))", re.IGNORECASE)


def _validate_tar_member(member: tarfile.TarInfo) -> str | None:
    """Reject unsafe archive entries; return normalized POSIX path or None if directory."""
    if member.issym() or member.islnk() or member.isdev() or member.isfifo():
        raise ValueError(f"Unsafe tar member type rejected: {member.name!r}")
    if member.isdir():
        return None
    if not member.isfile():
        raise ValueError(f"Unsupported tar member type rejected: {member.name!r}")
    raw_name = member.name.replace("\\", "/")
    if raw_name.startswith("/") or "\x00" in raw_name:
        raise ValueError(f"Absolute or NUL tar member path rejected: {member.name!r}")
    parts = PurePosixPath(raw_name).parts
    if any(p == ".." for p in parts):
        raise ValueError(f"Path traversal tar member rejected: {member.name!r}")
    if member.size > MAX_JSON_MEMBER_BYTES:
        raise ValueError(f"Tar member exceeds {MAX_JSON_MEMBER_BYTES} bytes: {member.name!r}")
    return "/".join(p for p in parts if p and p != ".")


def _read_json_member(tf: tarfile.TarFile, member: tarfile.TarInfo) -> dict[str, Any]:
    fp = tf.extractfile(member)
    if fp is None:
        return {}
    raw = fp.read(MAX_JSON_MEMBER_BYTES + 1)
    if len(raw) > MAX_JSON_MEMBER_BYTES:
        raise ValueError(f"Decompressed tar member exceeds size limit: {member.name!r}")
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object in {member.name!r}")
    return parsed


def _extract_error_code(error_obj: Any) -> str | None:
    if not isinstance(error_obj, Mapping):
        return None
    for key in ("code", "error_code", "kind", "type"):
        val = error_obj.get(key)
        if val:
            return str(val).strip()
    return None


def _extract_numeric_metric(container: Mapping[str, Any], *keys: str) -> float | None:
    for key in keys:
        val = container.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
            return float(val)
    return None


def _compact_env_snapshot(env: Mapping[str, Any]) -> dict[str, Any]:
    """Summarize inferbench.env_snapshot.v1 compute footprint without leaking IPs or secrets."""
    nodes = env.get("nodes") if isinstance(env.get("nodes"), list) else []
    services = env.get("services") if isinstance(env.get("services"), list) else []
    instances = env.get("service_instances") if isinstance(env.get("service_instances"), list) else []
    models: set[str] = set()
    vendors: Counter[str] = Counter()
    card_models: set[str] = set()
    node_keys: list[dict[str, Any]] = []
    node_total_cards = 0
    total_hbm_gib = 0.0
    allocated_devices: set[tuple[str, str]] = set()
    engines_seen: set[str] = set()
    architectures: set[str] = set()

    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        nid = str(node.get("node_id") or "")
        vendor = str(node.get("vendor") or "unknown").strip() or "unknown"
        vendors[vendor] += 1
        card_model = str(node.get("card_model") or "").strip()
        if card_model:
            card_models.add(card_model)
        cards = node.get("card_count")
        card_int = int(cards) if isinstance(cards, (int, float)) and not isinstance(cards, bool) and cards > 0 else 0
        hbm_each = node.get("hbm_per_card_gib")
        hbm_val = (
            float(hbm_each)
            if isinstance(hbm_each, (int, float)) and not isinstance(hbm_each, bool) and hbm_each > 0
            else 0.0
        )
        node_total_cards += card_int
        total_hbm_gib += card_int * hbm_val
        node_keys.append(
            {
                "node_id": nid,
                "vendor": vendor,
                "card_model": card_model,
                "card_count": card_int,
                "hbm_per_card_gib": round(hbm_val, 2) if hbm_val else None,
            }
        )

    for svc in services:
        if not isinstance(svc, Mapping):
            continue
        arch = str(svc.get("architecture") or "").strip()
        if arch:
            architectures.add(arch)
        for m in svc.get("models") or ():
            if m:
                models.add(str(m))
        for member in svc.get("members") or ():
            if not isinstance(member, Mapping):
                continue
            mnid = str(member.get("node_id") or "")
            for idx in member.get("physical_device_indices") or ():
                allocated_devices.add((mnid, str(idx)))

    for inst in instances:
        if not isinstance(inst, Mapping):
            continue
        eng = str(inst.get("engine") or "").strip()
        if eng:
            engines_seen.add(eng)
        inid = str(inst.get("node_id") or "")
        for m in inst.get("models") or ():
            if m:
                models.add(str(m))
        for idx in inst.get("physical_device_indices") or ():
            allocated_devices.add((inid, str(idx)))

    service_cards = len(allocated_devices)
    effective_cards = service_cards if service_cards > 0 else node_total_cards
    card_basis = "service_allocated" if service_cards > 0 else ("node_total" if node_total_cards > 0 else "unavailable")

    return sanitize_value(
        {
            "schema_version": str(env.get("schema_version") or ""),
            "capture_timing": str(env.get("capture_timing") or "unknown"),
            "node_count": len(nodes),
            "node_total_cards": node_total_cards,
            "service_allocated_cards": service_cards,
            "effective_cards": effective_cards,
            "card_basis": card_basis,
            "total_hbm_gib": round(total_hbm_gib, 2) if total_hbm_gib > 0 else None,
            "vendors": dict(sorted(vendors.items())),
            "card_models": sorted(card_models),
            "service_count": len(services),
            "architectures": sorted(architectures),
            "service_engines": sorted(engines_seen),
            "models": sorted(models),
            "nodes": node_keys,
        }
    )


def _run_duration_hours(started_at: Any, ended_at: Any) -> float | None:
    s_dt = parse_iso_dt(str(started_at) if started_at else None)
    e_dt = parse_iso_dt(str(ended_at) if ended_at else None)
    if s_dt is None or e_dt is None or e_dt <= s_dt:
        return None
    return (e_dt - s_dt).total_seconds() / 3600.0


def parse_export_archives(
    paths: Sequence[Path],
    *,
    start_utc: datetime | None = None,
    end_utc: datetime | None = None,
) -> dict[str, Any]:
    """Stream-parse one or more inferbench.export.v1 tar.gz archives without disk extraction."""
    archives_meta: list[dict[str, Any]] = []
    experiments_by_id: dict[str, dict[str, Any]] = {}
    runs_by_id: dict[str, dict[str, Any]] = {}
    env_by_run_id: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []

    for tar_path in paths:
        if not tar_path.is_file():
            raise FileNotFoundError(f"Export archive not found: {tar_path}")
        member_count = 0
        manifest: dict[str, Any] = {}
        with tarfile.open(tar_path, "r:gz") as tf:
            for member in tf:
                member_count += 1
                if member_count > MAX_TAR_MEMBERS:
                    raise ValueError(f"Archive exceeds member limit ({MAX_TAR_MEMBERS}): {tar_path.name}")
                norm = _validate_tar_member(member)
                if norm is None:
                    continue
                if norm == "manifest.json":
                    manifest = _read_json_member(tf, member)
                elif norm.startswith("experiments/") and norm.endswith("/experiment.json"):
                    parts = norm.split("/")
                    if len(parts) == 3:
                        payload = _read_json_member(tf, member)
                        exp = payload.get("experiment") if isinstance(payload.get("experiment"), Mapping) else payload
                        exp_id = str(exp.get("experiment_id") or parts[1])
                        experiments_by_id[exp_id] = sanitize_value(
                            {
                                "experiment_id": exp_id,
                                "name": str(exp.get("name") or ""),
                                "status": str(exp.get("status") or "UNKNOWN").upper(),
                                "origin": str(exp.get("origin") or payload.get("origin") or "unknown"),
                                "created_at": exp.get("created_at") or "",
                                "finished_at": exp.get("finished_at") or "",
                                "owner_name": str(exp.get("owner_name") or ""),
                                "created_by": str(exp.get("created_by") or ""),
                            }
                        )
                elif norm.startswith("experiments/") and norm.endswith("/run.json"):
                    parts = norm.split("/")
                    if len(parts) == 5 and parts[2] == "runs":
                        payload = _read_json_member(tf, member)
                        run = payload.get("run") if isinstance(payload.get("run"), Mapping) else payload
                        stages = payload.get("stages") if isinstance(payload.get("stages"), list) else []
                        run_id = str(run.get("run_id") or parts[3])
                        runs_by_id[run_id] = {
                            "run": dict(run),
                            "stages": [dict(s) for s in stages if isinstance(s, Mapping)],
                            "experiment_id": str(run.get("experiment_id") or parts[1]),
                        }
                elif norm.startswith("experiments/") and norm.endswith("/environment_snapshot.json"):
                    parts = norm.split("/")
                    if len(parts) == 5 and parts[2] == "runs":
                        env_by_run_id[parts[3]] = _compact_env_snapshot(_read_json_member(tf, member))

        if not manifest:
            warnings.append(f"Archive missing manifest.json: {tar_path.name}")
        archives_meta.append(
            sanitize_value(
                {
                    "archive_name": tar_path.name,
                    "export_id": str(manifest.get("export_id") or ""),
                    "schema_version": str(manifest.get("schema_version") or "unknown"),
                    "compat_mode": str(manifest.get("compat_mode") or ""),
                    "generated_at": str(manifest.get("generated_at") or ""),
                    "member_count": member_count,
                }
            )
        )

    status_counts: Counter[str] = Counter()
    origin_counts: Counter[str] = Counter()
    engine_counts: Counter[str] = Counter()
    load_mode_counts: Counter[str] = Counter()
    error_codes: Counter[str] = Counter()
    verdict_counts: Counter[str] = Counter()
    models_seen: set[str] = set()
    vendors_seen: Counter[str] = Counter()
    observed_nodes: dict[str, dict[str, Any]] = {}
    hbm_peaks: list[float] = []
    cache_hits: list[float] = []
    throughput_vals: list[float] = []
    tok_s_per_card_vals: list[float] = []
    goodput_tok_s_per_card_vals: list[float] = []
    slo_knees: list[float] = []
    bench_card_hours = 0.0
    bench_card_hours_runs = 0
    run_rows: list[dict[str, Any]] = []
    skipped_out_of_window = 0

    for run_id in sorted(runs_by_id):
        item = runs_by_id[run_id]
        run = item["run"]
        stages = item["stages"]
        exp_id = item["experiment_id"]
        exp_meta = experiments_by_id.get(exp_id, {})
        ts_ref = run.get("ended_at") or run.get("started_at") or exp_meta.get("created_at")
        if start_utc and end_utc and ts_ref and not in_window(str(ts_ref), start_utc, end_utc):
            skipped_out_of_window += 1
            continue

        status = str(run.get("status") or "UNKNOWN").upper()
        origin = str(run.get("origin") or exp_meta.get("origin") or "unknown")
        engine = str(run.get("engine") or "unknown")
        load_mode = str(run.get("load_mode") or "unknown")
        summary = run.get("summary") if isinstance(run.get("summary"), Mapping) else {}
        status_counts[status] += 1
        origin_counts[origin] += 1
        engine_counts[engine] += 1
        load_mode_counts[load_mode] += 1

        stage_failures = 0
        for st in stages:
            st_status = str(st.get("status") or "").upper()
            gv = str(st.get("gate_verdict") or "").upper()
            if gv:
                verdict_counts[gv] += 1
            if st_status in {"FAILED", "ERROR", "ABORTED"}:
                stage_failures += 1
                code = _extract_error_code(st.get("error")) or st_status
                error_codes[code] += 1

        throughput = _extract_numeric_metric(
            summary, "throughput_tok_s", "output_tok_s", "total_tok_s", "decode_tok_s"
        )
        prefill_tok_s = _extract_numeric_metric(summary, "prefill_tok_s", "input_tok_s")
        decode_tok_s = _extract_numeric_metric(summary, "decode_tok_s", "output_tok_s")
        goodput_tok_s = _extract_numeric_metric(summary, "goodput_tok_s", "effective_tok_s")
        goodput_rps = _extract_numeric_metric(summary, "goodput_rps")
        slo_knee = _extract_numeric_metric(summary, "slo_knee_concurrency", "max_slo_concurrency")
        cache_hit = _extract_numeric_metric(summary, "cache_hit_rate", "prefix_cache_hit_rate")
        ttft_p95 = _extract_numeric_metric(summary, "ttft_p95_ms", "p95_ttft_ms")
        tpot_p95 = _extract_numeric_metric(summary, "tpot_p95_ms", "p95_tpot_ms")
        hbm_peak = _extract_numeric_metric(summary, "hbm_peak_pct", "max_hbm_pct")
        dur_h = _run_duration_hours(run.get("started_at"), run.get("ended_at"))

        env_meta = env_by_run_id.get(run_id)
        effective_cards = 0
        card_basis = "unavailable"
        if env_meta:
            effective_cards = int(env_meta.get("effective_cards") or 0)
            card_basis = str(env_meta.get("card_basis") or "unavailable")
            for m in env_meta.get("models") or ():
                models_seen.add(str(m))
            for node_info in env_meta.get("nodes") or ():
                if not isinstance(node_info, Mapping):
                    continue
                nid = str(node_info.get("node_id") or "")
                if nid and nid not in observed_nodes:
                    observed_nodes[nid] = dict(node_info)
                    vendors_seen[str(node_info.get("vendor") or "unknown")] += 1

        tok_s_per_card = round(throughput / effective_cards, 2) if throughput is not None and effective_cards > 0 else None
        goodput_per_card = (
            round(goodput_tok_s / effective_cards, 2) if goodput_tok_s is not None and effective_cards > 0 else None
        )
        if throughput is not None:
            throughput_vals.append(throughput)
        if tok_s_per_card is not None:
            tok_s_per_card_vals.append(tok_s_per_card)
        if goodput_per_card is not None:
            goodput_tok_s_per_card_vals.append(goodput_per_card)
        if slo_knee is not None:
            slo_knees.append(slo_knee)
        if hbm_peak is not None:
            hbm_peaks.append(hbm_peak)
        if cache_hit is not None:
            cache_hits.append(cache_hit)
        if dur_h is not None and effective_cards > 0:
            bench_card_hours += dur_h * effective_cards
            bench_card_hours_runs += 1

        run_rows.append(
            sanitize_value(
                {
                    "run_id": run_id,
                    "experiment_id": exp_id,
                    "experiment_name": str(exp_meta.get("name") or ""),
                    "origin": origin,
                    "status": status,
                    "engine": engine,
                    "load_mode": load_mode,
                    "started_at": str(run.get("started_at") or ""),
                    "ended_at": str(run.get("ended_at") or ""),
                    "duration_hours": round(dur_h, 3) if dur_h is not None else None,
                    "stage_count": len(stages),
                    "stage_failures": stage_failures,
                    "throughput_tok_s": throughput,
                    "prefill_tok_s": prefill_tok_s,
                    "decode_tok_s": decode_tok_s,
                    "goodput_tok_s": goodput_tok_s,
                    "goodput_rps": goodput_rps,
                    "tok_s_per_card": tok_s_per_card,
                    "goodput_tok_s_per_card": goodput_per_card,
                    "effective_cards": effective_cards or None,
                    "card_basis": card_basis,
                    "slo_knee_concurrency": slo_knee,
                    "cache_hit_rate": cache_hit,
                    "ttft_p95_ms": ttft_p95,
                    "tpot_p95_ms": tpot_p95,
                    "hbm_peak_pct": hbm_peak,
                    "env_snapshot": (
                        {k: v for k, v in env_meta.items() if k != "nodes"} if env_meta else None
                    ),
                }
            )
        )

    observed_total_cards = sum(int(n.get("card_count") or 0) for n in observed_nodes.values())
    observed_total_hbm_gib = sum(
        int(n.get("card_count") or 0) * float(n.get("hbm_per_card_gib") or 0.0)
        for n in observed_nodes.values()
    )
    compute_output = sanitize_value(
        {
            "pool_scope": "observed_in_exports",
            "observed_node_count": len(observed_nodes),
            "observed_total_cards": observed_total_cards,
            "observed_total_hbm_gib": round(observed_total_hbm_gib, 2) if observed_total_hbm_gib > 0 else None,
            "bench_card_hours_measured": round(bench_card_hours, 2) if bench_card_hours_runs else None,
            "bench_card_hours_run_count": bench_card_hours_runs,
            "peak_throughput_tok_s": round(max(throughput_vals), 2) if throughput_vals else None,
            "peak_tok_s_per_card": round(max(tok_s_per_card_vals), 2) if tok_s_per_card_vals else None,
            "peak_goodput_tok_s_per_card": (
                round(max(goodput_tok_s_per_card_vals), 2) if goodput_tok_s_per_card_vals else None
            ),
            "best_slo_knee_concurrency": round(max(slo_knees), 2) if slo_knees else None,
            "avg_hbm_peak_pct": round(sum(hbm_peaks) / len(hbm_peaks), 2) if hbm_peaks else None,
            "avg_cache_hit_rate": round(sum(cache_hits) / len(cache_hits), 4) if cache_hits else None,
            "pool_daily_token_formula": "online_cards * measured_goodput_tok_s_per_card * 86400 * target_utilization",
        }
    )

    total_runs = len(run_rows)
    completed_runs = status_counts.get("COMPLETED", 0) + status_counts.get("SUCCEEDED", 0)
    return {
        "source_tag": "导出快照实测",
        "archives": archives_meta,
        "experiment_count": len({r["experiment_id"] for r in run_rows}),
        "run_count": total_runs,
        "skipped_out_of_window": skipped_out_of_window,
        "success_rate": round(completed_runs / total_runs, 4) if total_runs else None,
        "status_counts": dict(sorted(status_counts.items())),
        "origin_counts": dict(sorted(origin_counts.items())),
        "engine_counts": dict(sorted(engine_counts.items())),
        "load_mode_counts": dict(sorted(load_mode_counts.items())),
        "gate_verdict_counts": dict(sorted(verdict_counts.items())),
        "top_error_codes": [{"code": k, "count": v} for k, v in error_codes.most_common(10)],
        "models_seen": sorted(models_seen),
        "vendors_seen": dict(sorted(vendors_seen.items())),
        "env_snapshot_coverage": sum(1 for r in run_rows if r.get("env_snapshot")),
        "compute_output": compute_output,
        "runs": run_rows,
        "warnings": warnings,
    }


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
        created_at = iss.get("createdAt") or iss.get("created_at")
        closed_at = iss.get("closedAt") or iss.get("closed_at")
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
        merged_at = pr.get("mergedAt") or pr.get("merged_at")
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
        pub_at = rel.get("publishedAt") or rel.get("published_at") or rel.get("createdAt")
        if in_window(str(pub_at) if pub_at else None, start_utc, end_utc):
            window_releases.append(
                sanitize_value(
                    {
                        "tag": str(rel.get("tagName") or rel.get("tag_name") or ""),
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
        "prs_by_category": {k: sorted(v, key=lambda x: x.get("number") or 0, reverse=True) for k, v in sorted(pr_by_category.items())},
        "open_prs": sorted(open_prs, key=lambda x: x.get("number") or 0, reverse=True),
        "open_issues": sorted(issues_open_backlog, key=lambda x: x.get("number") or 0, reverse=True),
        "issues_closed": sorted(issues_closed, key=lambda x: x.get("number") or 0, reverse=True),
        "issue_to_pr_cycle_hours": {
            "sample_count": len(cycle_hours),
            "median": _percentile(cycle_hours, 0.5),
            "p90": _percentile(cycle_hours, 0.9),
        },
    }
