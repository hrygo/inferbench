"""CSV, downsampled series query, and cluster_state payload helpers for cluster_metrics_mirror."""

from __future__ import annotations

import csv
import gzip
import io
import json
import sqlite3
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_NS_PER_SEC = 1_000_000_000

SUMMARY_CSV_COLUMNS: tuple[str, ...] = (
    "service_id",
    "service_name",
    "instance_id",
    "node_id",
    "role",
    "model",
    "engine",
    "card_count",
    "card_ownership",
    "window_start_ns",
    "window_end_ns",
    "prompt_tokens_total",
    "generation_tokens_total",
    "cached_tokens_total",
    "total_tokens_total",
    "input_tok_s_avg",
    "input_tok_s_peak",
    "output_tok_s_avg",
    "output_tok_s_peak",
    "output_tok_s_per_gpu_avg",
    "goodput_tok_s_per_gpu_avg",
    "spec_accept_rate",
    "hbm_used_gib_peak",
    "hbm_pct_avg",
    "hbm_pct_peak",
    "kv_cache_pct_peak",
    "ttft_p50_ms",
    "ttft_p95_ms",
    "tpot_p95_ms",
    "engine_ttft_win_p95_ms",
    "engine_tpot_win_p95_ms",
    "engine_ttft_win_avg_ms",
    "engine_tpot_win_avg_ms",
    "engine_prefill_time_avg_ms",
    "engine_decode_time_avg_ms",
    "retracted_delta",
)


def _safe_json(raw: Any, fallback: Any) -> Any:
    if raw is None:
        return fallback
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except Exception:
        return fallback


def write_summary_csv(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(SUMMARY_CSV_COLUMNS))
        writer.writeheader()
        for r in rows:
            writer.writerow({col: ("" if r.get(col) is None else r.get(col)) for col in SUMMARY_CSV_COLUMNS})


def read_summary_csv(raw_bytes: bytes) -> list[dict[str, Any]]:
    text = raw_bytes.decode("utf-8", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    int_cols = {
        "card_count",
        "window_start_ns",
        "window_end_ns",
        "prompt_tokens_total",
        "generation_tokens_total",
        "cached_tokens_total",
        "total_tokens_total",
        "retracted_delta",
    }
    str_cols = {
        "service_id",
        "service_name",
        "instance_id",
        "node_id",
        "role",
        "model",
        "engine",
        "card_ownership",
    }
    out: list[dict[str, Any]] = []
    for row in reader:
        parsed: dict[str, Any] = {}
        for col in SUMMARY_CSV_COLUMNS:
            val = row.get(col)
            if val is None or val == "":
                parsed[col] = (
                    ""
                    if col in str_cols
                    else (
                        0
                        if col in ("card_count", "window_start_ns", "window_end_ns", "retracted_delta")
                        else None
                    )
                )
            elif col in str_cols:
                parsed[col] = str(val)
            elif col in int_cols:
                parsed[col] = int(float(val))
            else:
                parsed[col] = float(val)
        out.append(parsed)
    return out


def downsample_instance_series(
    points: Sequence[Mapping[str, Any]],
    *,
    max_points: int = 300,
) -> list[dict[str, Any]]:
    """Equal-width ts_ns bucket downsampling: max for *_peak*/*_p95*/kv, avg for *_win_avg*/output_tok_s*."""
    cap = max(1, min(1000, int(max_points)))
    if not points:
        return []
    ordered = sorted(points, key=lambda p: int(p.get("ts_ns") or 0))
    if len(ordered) <= cap:
        return [_project_series_point(p) for p in ordered]

    t_min = int(ordered[0]["ts_ns"])
    t_max = int(ordered[-1]["ts_ns"])
    span = max(1, t_max - t_min)
    bucket_width = span / cap

    buckets: dict[int, list[Mapping[str, Any]]] = defaultdict(list)
    for pt in ordered:
        b_idx = min(cap - 1, int((int(pt["ts_ns"]) - t_min) / bucket_width))
        buckets[b_idx].append(pt)

    max_fields = (
        "ttft_p95_ms",
        "engine_ttft_win_p95_ms",
        "tpot_p95_ms",
        "engine_tpot_win_p95_ms",
        "inst_hbm_peak_pct",
        "engine_kv_cache_usage_pct",
    )
    avg_fields = (
        "engine_ttft_win_avg_ms",
        "engine_tpot_win_avg_ms",
        "output_tok_s",
        "output_tok_s_per_gpu",
    )

    out: list[dict[str, Any]] = []
    for b_idx in sorted(buckets):
        grp = buckets[b_idx]
        rep: dict[str, Any] = {"ts_ns": int(grp[-1]["ts_ns"])}
        for f in max_fields:
            vals = [float(g[f]) for g in grp if g.get(f) is not None]
            rep[f] = round(max(vals), 4) if vals else None
        for f in avg_fields:
            vals = [float(g[f]) for g in grp if g.get(f) is not None]
            rep[f] = round(sum(vals) / len(vals), 4) if vals else None
        out.append(rep)
    return out


def downsample_instance_series_stream(
    rows: Iterator[Mapping[str, Any]],
    *,
    t_min: int,
    t_max: int,
    max_points: int = 300,
) -> list[dict[str, Any]]:
    """Streaming O(max_points) equal-width ts_ns bucket downsampler for ordered ts_ns rows."""
    cap = max(1, min(1000, int(max_points)))
    span = max(1, int(t_max) - int(t_min))
    bucket_width = span / cap
    max_fields = (
        "ttft_p95_ms",
        "engine_ttft_win_p95_ms",
        "tpot_p95_ms",
        "engine_tpot_win_p95_ms",
        "inst_hbm_peak_pct",
        "engine_kv_cache_usage_pct",
    )
    avg_fields = (
        "engine_ttft_win_avg_ms",
        "engine_tpot_win_avg_ms",
        "output_tok_s",
        "output_tok_s_per_gpu",
    )
    buckets: dict[int, dict[str, Any]] = {}
    for pt in rows:
        ts_ns = int(pt.get("ts_ns") or 0)
        b_idx = max(0, min(cap - 1, int((ts_ns - t_min) / bucket_width)))
        acc = buckets.get(b_idx)
        if acc is None:
            acc = {"ts_ns": ts_ns, "max": {}, "avg_sum": {}, "avg_cnt": {}}
            buckets[b_idx] = acc
        else:
            acc["ts_ns"] = ts_ns
        max_map = acc["max"]
        for f in max_fields:
            v = pt.get(f)
            if v is not None:
                fv = float(v)
                prev = max_map.get(f)
                if prev is None or fv > prev:
                    max_map[f] = fv
        sum_map = acc["avg_sum"]
        cnt_map = acc["avg_cnt"]
        for f in avg_fields:
            v = pt.get(f)
            if v is not None:
                sum_map[f] = sum_map.get(f, 0.0) + float(v)
                cnt_map[f] = cnt_map.get(f, 0) + 1
    out: list[dict[str, Any]] = []
    for b_idx in sorted(buckets):
        acc = buckets[b_idx]
        rep: dict[str, Any] = {"ts_ns": int(acc["ts_ns"])}
        max_map = acc["max"]
        for f in max_fields:
            rep[f] = round(max_map[f], 4) if f in max_map else None
        sum_map = acc["avg_sum"]
        cnt_map = acc["avg_cnt"]
        for f in avg_fields:
            rep[f] = round(sum_map[f] / cnt_map[f], 4) if cnt_map.get(f, 0) > 0 else None
        out.append(rep)
    return out


def _project_series_point(pt: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "ts_ns": int(pt.get("ts_ns") or 0),
        "ttft_p95_ms": _opt_float(pt.get("ttft_p95_ms")),
        "engine_ttft_win_p95_ms": _opt_float(pt.get("engine_ttft_win_p95_ms")),
        "engine_ttft_win_avg_ms": _opt_float(pt.get("engine_ttft_win_avg_ms")),
        "tpot_p95_ms": _opt_float(pt.get("tpot_p95_ms")),
        "engine_tpot_win_p95_ms": _opt_float(pt.get("engine_tpot_win_p95_ms")),
        "engine_tpot_win_avg_ms": _opt_float(pt.get("engine_tpot_win_avg_ms")),
        "inst_hbm_peak_pct": _opt_float(pt.get("inst_hbm_peak_pct")),
        "engine_kv_cache_usage_pct": _opt_float(pt.get("engine_kv_cache_usage_pct")),
        "output_tok_s": _opt_float(pt.get("output_tok_s")),
        "output_tok_s_per_gpu": _opt_float(pt.get("output_tok_s_per_gpu")),
    }


def iter_series_tuples_from_wide_gz(wide_gz_path: Path) -> Iterator[tuple[Any, ...]]:
    """Stream projected narrow series tuples from instance_metrics_wide.jsonl.gz for mirror.db clustering."""
    if not wide_gz_path.is_file():
        return
    with gzip.open(wide_gz_path, mode="rt", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, Mapping):
                continue
            inst_id = str(row.get("instance_id") or "")
            ts_ns = int(row.get("ts_ns") or 0)
            if not inst_id or ts_ns <= 0:
                continue
            yield (
                inst_id,
                str(row.get("service_id") or ""),
                str(row.get("node_id") or ""),
                str(row.get("role") or "unified"),
                ts_ns,
                _opt_float(row.get("output_tok_s")),
                _opt_float(row.get("output_tok_s_per_gpu")),
                _opt_float(row.get("ttft_p95_ms")),
                _opt_float(row.get("engine_ttft_win_p95_ms")),
                _opt_float(row.get("engine_ttft_win_avg_ms")),
                _opt_float(row.get("tpot_p95_ms")),
                _opt_float(row.get("engine_tpot_win_p95_ms")),
                _opt_float(row.get("engine_tpot_win_avg_ms")),
                _opt_float(row.get("inst_hbm_peak_pct")),
                _opt_float(row.get("engine_kv_cache_usage_pct")),
            )


def query_series_from_wide_gz(
    wide_gz_path: Path,
    *,
    instance_id: str,
    service_id: str | None = None,
    node_id: str | None = None,
    role: str | None = None,
    from_ns: int | None = None,
    to_ns: int | None = None,
    max_points: int = 300,
) -> list[dict[str, Any]]:
    """Stream-scan instance_metrics_wide.jsonl.gz with JSON-encoded substring fast filter."""
    if not wide_gz_path.is_file():
        return []
    # Pre-encode JSON string content of instance_id to skip 90%+ non-matching lines before json.loads.
    needle = json.dumps(instance_id, ensure_ascii=False)[1:-1]
    ascii_needle = json.dumps(instance_id, ensure_ascii=True)[1:-1]
    check_identical = needle == ascii_needle
    matched: list[dict[str, Any]] = []
    with gzip.open(wide_gz_path, mode="rt", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            if check_identical:
                if needle not in line:
                    continue
            elif needle not in line and ascii_needle not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if str(row.get("instance_id") or "") != instance_id:
                continue
            if service_id and str(row.get("service_id") or "") != service_id:
                continue
            if node_id and str(row.get("node_id") or "") != node_id:
                continue
            if role and str(row.get("role") or "") != role:
                continue
            ts = int(row.get("ts_ns") or 0)
            if from_ns is not None and ts < from_ns:
                continue
            if to_ns is not None and ts > to_ns:
                continue
            matched.append(_project_series_point(row))
    return downsample_instance_series(matched, max_points=max_points)


def compute_metrics_coverage(
    summary_rows: Sequence[Mapping[str, Any]],
    *,
    has_wide_series: bool,
    profile: str = "standard",
) -> dict[str, Any]:
    """Compute zero-PII aggregate telemetry coverage counts for self-diagnosis UI banners."""
    total = len(summary_rows)
    throughput_cov = 0
    client_p95_cov = 0
    engine_p95_cov = 0
    engine_avg_cov = 0
    ttft_any = 0
    tpot_any = 0
    ttft_eng_p95 = 0
    ttft_eng_avg = 0
    tpot_eng_p95 = 0
    tpot_eng_avg = 0
    node_fallback = 0
    for r in summary_rows:
        if r.get("output_tok_s_avg") is not None or r.get("input_tok_s_avg") is not None:
            throughput_cov += 1
        if r.get("ttft_p95_ms") is not None or r.get("tpot_p95_ms") is not None:
            client_p95_cov += 1
        if r.get("engine_ttft_win_p95_ms") is not None or r.get("engine_tpot_win_p95_ms") is not None:
            engine_p95_cov += 1
        if (
            r.get("engine_ttft_win_avg_ms") is not None
            or r.get("engine_tpot_win_avg_ms") is not None
            or r.get("engine_ttft_win_p95_ms") is not None
            or r.get("engine_tpot_win_p95_ms") is not None
        ):
            engine_avg_cov += 1
        if (
            r.get("ttft_p95_ms") is not None
            or r.get("engine_ttft_win_p95_ms") is not None
            or r.get("engine_ttft_win_avg_ms") is not None
        ):
            ttft_any += 1
        if r.get("ttft_p95_ms") is None:
            if r.get("engine_ttft_win_p95_ms") is not None:
                ttft_eng_p95 += 1
            elif r.get("engine_ttft_win_avg_ms") is not None:
                ttft_eng_avg += 1
        if (
            r.get("tpot_p95_ms") is not None
            or r.get("engine_tpot_win_p95_ms") is not None
            or r.get("engine_tpot_win_avg_ms") is not None
        ):
            tpot_any += 1
        if r.get("tpot_p95_ms") is None:
            if r.get("engine_tpot_win_p95_ms") is not None:
                tpot_eng_p95 += 1
            elif r.get("engine_tpot_win_avg_ms") is not None:
                tpot_eng_avg += 1
        if str(r.get("card_ownership") or "") == "node_fallback":
            node_fallback += 1
    return {
        "total_instances": total,
        "throughput_covered_instances": throughput_cov,
        "client_p95_covered_instances": client_p95_cov,
        "engine_p95_covered_instances": engine_p95_cov,
        "engine_latency_covered_instances": engine_avg_cov,
        "ttft_any_count": ttft_any,
        "tpot_any_count": tpot_any,
        "ttft_engine_p95_count": ttft_eng_p95,
        "ttft_engine_avg_count": ttft_eng_avg,
        "tpot_engine_p95_count": tpot_eng_p95,
        "tpot_engine_avg_count": tpot_eng_avg,
        "node_fallback_instances": node_fallback,
        "has_wide_series": bool(has_wide_series),
        "profile": str(profile or "standard"),
    }


def collect_cluster_state_payload(
    control_db_path: Path,
    telemetry_db_path: Path | None = None,
) -> dict[str, Any]:
    """Snapshot cluster_state/ domain payloads from SQLite tables."""
    nodes: list[dict[str, Any]] = []
    services: list[dict[str, Any]] = []
    members: list[dict[str, Any]] = []
    node_topologies: list[dict[str, Any]] = []
    topology_changes: list[dict[str, Any]] = []
    node_snapshots: list[dict[str, Any]] = []

    if control_db_path.is_file():
        conn = sqlite3.connect(str(control_db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            tables = {str(r["name"]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "nodes" in tables:
                nodes = [dict(r) for r in conn.execute("SELECT * FROM nodes ORDER BY node_id ASC").fetchall()]
            if "inference_services" in tables:
                services = [dict(r) for r in conn.execute("SELECT * FROM inference_services ORDER BY service_id ASC").fetchall()]
            if "inference_service_members" in tables:
                members = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM inference_service_members ORDER BY service_id ASC, node_id ASC, instance_id ASC"
                    ).fetchall()
                ]
            if "node_topology_snapshots" in tables:
                node_topologies = [
                    dict(r) for r in conn.execute("SELECT * FROM node_topology_snapshots ORDER BY node_id ASC").fetchall()
                ]
            if "topology_change_events" in tables:
                topology_changes = [
                    dict(r)
                    for r in conn.execute("SELECT * FROM topology_change_events ORDER BY ts DESC LIMIT 500").fetchall()
                ]
        finally:
            conn.close()

    if telemetry_db_path and telemetry_db_path.is_file():
        tconn = sqlite3.connect(str(telemetry_db_path), timeout=30.0)
        tconn.row_factory = sqlite3.Row
        try:
            tables = {str(r["name"]) for r in tconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "node_runtime_snapshot" in tables:
                node_snapshots = [
                    dict(r) for r in tconn.execute("SELECT * FROM node_runtime_snapshot ORDER BY node_id ASC").fetchall()
                ]
        finally:
            tconn.close()

    members_by_svc: dict[str, list[dict[str, Any]]] = defaultdict(list)
    node_map = {str(n.get("node_id") or ""): n for n in nodes}
    for m in members:
        for raw_key, parsed_key in (("physical_device_indices_json", "physical_device_indices"), ("metrics_urls_json", "metrics_urls")):
            if raw_key in m and isinstance(m.get(raw_key), str):
                try:
                    m[parsed_key] = json.loads(m.get(raw_key) or "[]")
                except (TypeError, ValueError):
                    m[parsed_key] = []
        members_by_svc[str(m["service_id"])].append(m)
    enriched_services = []
    for svc in services:
        enriched = dict(svc)
        for raw_key, parsed_key in (
            ("models_json", "models"),
            ("entry_urls_json", "entry_urls"),
            ("user_overrides_json", "user_overrides"),
            ("discovered_snapshot_json", "discovered_snapshot"),
        ):
            if raw_key in svc and isinstance(svc.get(raw_key), str):
                try:
                    enriched[parsed_key] = json.loads(svc.get(raw_key) or "null")
                except (TypeError, ValueError):
                    enriched[parsed_key] = [] if parsed_key in ("models", "entry_urls") else {}
        if not isinstance(enriched.get("models"), list):
            enriched["models"] = []
        if not isinstance(enriched.get("entry_urls"), list):
            enriched["entry_urls"] = []
        enriched["effective_entry_urls"] = list(enriched.get("entry_urls") or [])
        enriched["effective_dp_size"] = int(svc.get("dp_size") or 1)
        enriched["members"] = members_by_svc.get(str(svc["service_id"]), [])
        enriched_services.append(enriched)

    instances: list[dict[str, Any]] = []
    for m in members:
        nid = str(m.get("node_id") or "")
        node = node_map.get(nid, {})
        svc = next((s for s in enriched_services if str(s.get("service_id")) == str(m.get("service_id"))), {})
        instances.append(
            {
                "instance_id": str(m.get("instance_id") or f"{m.get('service_id', '')}:{nid}"),
                "service_id": str(m.get("service_id") or ""),
                "node_id": nid,
                "host_ip": str(node.get("host_ip") or ""),
                "engine": str(node.get("vendor") or ""),
                "role": str(m.get("role") or "unified"),
                "parallelism": {},
                "models": list(svc.get("models") or []),
                "listen_ports": [],
                "physical_device_indices": list(m.get("physical_device_indices") or []),
                "metrics_urls": list(m.get("metrics_urls") or []),
            }
        )

    global_topology = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "node_count": len(nodes),
        "service_count": len(services),
        "member_count": len(members),
        "nodes": nodes,
        "instances": instances,
        "edges": [],
        "clusters": [],
        "services": [
            {
                "service_id": s["service_id"],
                "display_name": s.get("display_name", ""),
                "architecture": s.get("architecture", "standalone"),
                "status": s.get("status", "active"),
                "members": members_by_svc.get(str(s["service_id"]), []),
            }
            for s in services
        ],
    }

    return {
        "nodes": nodes,
        "node_runtime_snapshots": node_snapshots,
        "services": enriched_services,
        "service_members": members,
        "node_topologies": node_topologies,
        "global_topology": global_topology,
        "topology_changes": topology_changes,
    }


def _nearest_progress(
    samples: Sequence[Mapping[str, Any]],
    ts_ns: int,
    *,
    max_skew_ns: int = 15 * _NS_PER_SEC,
) -> Mapping[str, Any] | None:
    if not samples:
        return None
    best: Mapping[str, Any] | None = None
    best_diff = max_skew_ns + 1
    for item in samples:
        diff = abs(int(item.get("ts_ns") or 0) - ts_ns)
        if diff < best_diff:
            best_diff = diff
            best = item
    return best if best_diff <= max_skew_ns else None


def _opt_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return None


def _opt_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None
