"""Streaming read-only parser for inferbench.mirror.v2 archives (strict v2 only, no backward compat).

Never extracts files to disk. Enforces mirror.v2 safety bounds:
- Rejects non-mirror.v2 archives and archives missing header.json or manifest.json.
- Rejects symlinks, hardlinks, devices, FIFOs, absolute paths, NUL bytes, '..' traversal, duplicates.
- Caps member count (<= 10,000), single JSON/CSV member size (<= 32 MiB), total uncompressed
  bytes (<= 2 GiB), and compression ratio (<= 100x).
- Verifies required header_sha256 and manifest.json per-file SHA-256 checksums by default.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import tarfile
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from . import MIRROR_SCHEMA_VERSION
from .redaction import (
    dt_in_window,
    in_window,
    ns_to_utc_dt,
    opt_float,
    opt_int,
    parse_iso_dt,
    parse_json_field,
    sanitize_value,
)

MAX_TAR_MEMBERS = 10_000
MAX_MEMBER_BYTES = 32 * 1024 * 1024
MAX_TOTAL_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024
MAX_COMPRESSION_RATIO = 100.0
_CHUNK_BYTES = 256 * 1024


def _validate_tar_member(member: tarfile.TarInfo) -> str | None:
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
    norm = "/".join(p for p in parts if p and p != ".")
    if not norm:
        raise ValueError(f"Empty tar member path rejected: {member.name!r}")
    return norm


def _stream_member_bytes(
    tf: tarfile.TarFile,
    member: tarfile.TarInfo,
    *,
    store_bytes: bool,
    max_store_bytes: int = MAX_MEMBER_BYTES,
) -> tuple[str, int, bytes | None]:
    """Stream-hash a tar member; optionally return its raw bytes if within max_store_bytes."""
    h = hashlib.sha256()
    total = 0
    buf = io.BytesIO() if store_bytes else None
    fp = tf.extractfile(member)
    if fp is None:
        return h.hexdigest(), 0, (b"" if store_bytes else None)
    while True:
        chunk = fp.read(_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if store_bytes and total > max_store_bytes:
            raise ValueError(f"Tar member exceeds {max_store_bytes} bytes: {member.name!r}")
        h.update(chunk)
        if buf is not None:
            buf.write(chunk)
    return h.hexdigest(), total, (buf.getvalue() if buf is not None else None)


def _decode_json_bytes(raw: bytes, label: str) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid JSON in {label!r}: {exc}") from exc


def _extract_error_info(error_obj: Any) -> tuple[str | None, str]:
    if not isinstance(error_obj, Mapping):
        return None, "unknown"
    code = None
    for key in ("code", "error_code", "kind", "type"):
        val = error_obj.get(key)
        if val:
            code = str(val).strip()
            break
    layer = str(error_obj.get("layer") or "unknown").strip() or "unknown"
    return code, layer


def _run_duration_hours(started_at: Any, ended_at: Any) -> float | None:
    s_dt = parse_iso_dt(str(started_at) if started_at else None)
    e_dt = parse_iso_dt(str(ended_at) if ended_at else None)
    if s_dt is None or e_dt is None or e_dt <= s_dt:
        return None
    return (e_dt - s_dt).total_seconds() / 3600.0


def _avg_opt(values: Sequence[float], digits: int = 2) -> float | None:
    return round(sum(values) / len(values), digits) if values else None


def _max_opt(values: Sequence[float], digits: int = 2) -> float | None:
    return round(max(values), digits) if values else None


def _parse_cluster_node(raw: Mapping[str, Any]) -> dict[str, Any]:
    caps = parse_json_field(raw.get("capabilities_json"), {})
    card_count = opt_int(raw.get("card_count")) or opt_int(caps.get("card_count")) or 0
    hbm_per_card = opt_float(raw.get("hbm_per_card_gib")) or opt_float(caps.get("hbm_per_card_gib")) or 0.0
    total_hbm = round(card_count * hbm_per_card, 2) if (card_count > 0 and hbm_per_card > 0) else None
    return {
        "node_id": str(raw.get("node_id") or ""),
        "vendor": str(raw.get("vendor") or caps.get("vendor") or "unknown").strip() or "unknown",
        "arch": str(raw.get("arch") or caps.get("arch") or "").strip(),
        "status": str(raw.get("status") or "unknown").strip().lower(),
        "agent_version": str(raw.get("agent_version") or "").strip(),
        "card_count": card_count,
        "card_model": str(raw.get("card_model") or caps.get("card_model") or "").strip(),
        "hbm_per_card_gib": round(hbm_per_card, 2) if hbm_per_card > 0 else None,
        "total_hbm_gib": total_hbm,
    }


def _compact_env_snapshot(env: Mapping[str, Any]) -> dict[str, Any]:
    """Summarize inferbench.env_snapshot.v1 footprint without leaking IPs or secrets."""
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
        parsed = _parse_cluster_node(node)
        vendors[parsed["vendor"]] += 1
        if parsed["card_model"]:
            card_models.add(parsed["card_model"])
        node_total_cards += int(parsed["card_count"])
        if parsed["total_hbm_gib"]:
            total_hbm_gib += float(parsed["total_hbm_gib"])
        node_keys.append(parsed)

    for svc in services:
        if not isinstance(svc, Mapping):
            continue
        arch = str(svc.get("architecture") or "").strip()
        if arch:
            architectures.add(arch)
        for m in parse_json_field(svc.get("models"), []):
            if m:
                models.add(str(m))
        for member in svc.get("members") or ():
            if not isinstance(member, Mapping):
                continue
            mnid = str(member.get("node_id") or "")
            indices = parse_json_field(member.get("physical_device_indices"), [])
            for idx in indices:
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


def _iter_gzip_jsonl(raw_gz: bytes) -> Iterator[dict[str, Any]]:
    with gzip.GzipFile(fileobj=io.BytesIO(raw_gz), mode="rb") as gz:
        text_stream = io.TextIOWrapper(gz, encoding="utf-8", errors="replace")
        for line in text_stream:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                yield obj


def _parse_instance_metrics_csv(raw_bytes: bytes) -> list[dict[str, Any]]:
    text = raw_bytes.decode("utf-8", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    rows: list[dict[str, Any]] = []
    for row in reader:
        rows.append(
            sanitize_value(
                {
                    "service_id": str(row.get("service_id") or ""),
                    "service_name": str(row.get("service_name") or ""),
                    "instance_id": str(row.get("instance_id") or ""),
                    "node_id": str(row.get("node_id") or ""),
                    "role": str(row.get("role") or "unified"),
                    "model": str(row.get("model") or ""),
                    "engine": str(row.get("engine") or ""),
                    "card_count": opt_int(row.get("card_count")) or 0,
                    "card_ownership": str(row.get("card_ownership") or "node_fallback").strip().lower(),
                    "window_start_ns": opt_int(row.get("window_start_ns")),
                    "window_end_ns": opt_int(row.get("window_end_ns")),
                    "prompt_tokens_total": opt_int(row.get("prompt_tokens_total")),
                    "generation_tokens_total": opt_int(row.get("generation_tokens_total")),
                    "cached_tokens_total": opt_int(row.get("cached_tokens_total")),
                    "total_tokens_total": opt_int(row.get("total_tokens_total")),
                    "input_tok_s_avg": opt_float(row.get("input_tok_s_avg")),
                    "input_tok_s_peak": opt_float(row.get("input_tok_s_peak")),
                    "output_tok_s_avg": opt_float(row.get("output_tok_s_avg")),
                    "output_tok_s_peak": opt_float(row.get("output_tok_s_peak")),
                    "output_tok_s_per_gpu_avg": opt_float(row.get("output_tok_s_per_gpu_avg")),
                    "goodput_tok_s_per_gpu_avg": opt_float(row.get("goodput_tok_s_per_gpu_avg")),
                    "spec_accept_rate": opt_float(row.get("spec_accept_rate")),
                    "hbm_used_gib_peak": opt_float(row.get("hbm_used_gib_peak")),
                    "hbm_pct_avg": opt_float(row.get("hbm_pct_avg")),
                    "hbm_pct_peak": opt_float(row.get("hbm_pct_peak")),
                    "kv_cache_pct_peak": opt_float(row.get("kv_cache_pct_peak")),
                    "ttft_p50_ms": opt_float(row.get("ttft_p50_ms")),
                    "ttft_p95_ms": opt_float(row.get("ttft_p95_ms")),
                    "tpot_p95_ms": opt_float(row.get("tpot_p95_ms")),
                    "engine_ttft_win_avg_ms": opt_float(row.get("engine_ttft_win_avg_ms")),
                    "engine_tpot_win_avg_ms": opt_float(row.get("engine_tpot_win_avg_ms")),
                    "retracted_delta": opt_int(row.get("retracted_delta")),
                }
            )
        )
    return rows


def _summarize_instance_metrics(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    ownership_counts: Counter[str] = Counter()
    excl_out_per_gpu: list[float] = []
    excl_goodput_per_gpu: list[float] = []
    spec_rates: list[float] = []
    hbm_peaks: list[float] = []
    kv_peaks: list[float] = []
    prompt_sum = 0
    gen_sum = 0
    cached_sum = 0
    has_prompt = has_gen = has_cached = False
    retracted_vals: list[int] = []

    for r in rows:
        own = str(r.get("card_ownership") or "node_fallback")
        ownership_counts[own] += 1
        # Enforce strict exclusive-only rule for per-GPU throughput & goodput.
        if own == "exclusive":
            v_out = opt_float(r.get("output_tok_s_per_gpu_avg"))
            v_gp = opt_float(r.get("goodput_tok_s_per_gpu_avg"))
            if v_out is not None:
                excl_out_per_gpu.append(v_out)
            if v_gp is not None:
                excl_goodput_per_gpu.append(v_gp)
        sr = opt_float(r.get("spec_accept_rate"))
        if sr is not None:
            spec_rates.append(sr)
        hp = opt_float(r.get("hbm_pct_peak"))
        if hp is not None:
            hbm_peaks.append(hp)
        kv = opt_float(r.get("kv_cache_pct_peak"))
        if kv is not None:
            kv_peaks.append(kv)
        pt = opt_int(r.get("prompt_tokens_total"))
        if pt is not None:
            prompt_sum += pt
            has_prompt = True
        gt = opt_int(r.get("generation_tokens_total"))
        if gt is not None:
            gen_sum += gt
            has_gen = True
        ct = opt_int(r.get("cached_tokens_total"))
        if ct is not None:
            cached_sum += ct
            has_cached = True
        rd = opt_int(r.get("retracted_delta"))
        if rd is not None:
            retracted_vals.append(rd)

    return {
        "instance_count": len(rows),
        "ownership_counts": dict(sorted(ownership_counts.items())),
        "exclusive_output_tok_s_per_gpu_peak": _max_opt(excl_out_per_gpu),
        "exclusive_output_tok_s_per_gpu_avg": _avg_opt(excl_out_per_gpu),
        "exclusive_goodput_tok_s_per_gpu_peak": _max_opt(excl_goodput_per_gpu),
        "exclusive_goodput_tok_s_per_gpu_avg": _avg_opt(excl_goodput_per_gpu),
        "avg_spec_accept_rate": _avg_opt(spec_rates, digits=4),
        "hbm_pct_peak_max": _max_opt(hbm_peaks),
        "kv_cache_pct_peak_max": _max_opt(kv_peaks),
        "total_prompt_tokens": prompt_sum if has_prompt else None,
        "total_generation_tokens": gen_sum if has_gen else None,
        "total_cached_tokens": cached_sum if has_cached else None,
        "retracted_delta_total": sum(retracted_vals) if retracted_vals else None,
        "instances": [dict(r) for r in rows],
    }


def _summarize_rollup_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    start_utc: datetime | None,
    end_utc: datetime | None,
) -> dict[str, Any]:
    in_win_rows = [
        r for r in rows if dt_in_window(ns_to_utc_dt(r.get("bucket_ts_ns")), start_utc, end_utc)
    ]
    by_gran: dict[str, list[Mapping[str, Any]]] = {"15m": [], "1m": []}
    for r in in_win_rows:
        g = str(r.get("granularity") or "").strip().lower()
        by_gran.setdefault(g, []).append(r)

    chosen_gran = "15m" if by_gran.get("15m") else ("1m" if by_gran.get("1m") else "")
    selected = by_gran.get(chosen_gran, []) if chosen_gran else in_win_rows

    hbm_avgs = [v for r in selected if (v := opt_float(r.get("hbm_peak_pct_avg"))) is not None]
    hbm_maxs = [v for r in selected if (v := opt_float(r.get("hbm_peak_pct_max"))) is not None]
    util_avgs = [v for r in selected if (v := opt_float(r.get("card_util_avg_pct_avg"))) is not None]
    util_maxs = [v for r in selected if (v := opt_float(r.get("card_util_avg_pct_max"))) is not None]
    kv_avgs = [v for r in selected if (v := opt_float(r.get("engine_kv_cache_usage_pct_avg"))) is not None]
    kv_maxs = [v for r in selected if (v := opt_float(r.get("engine_kv_cache_usage_pct_max"))) is not None]
    hit_avgs = [v for r in selected if (v := opt_float(r.get("engine_cache_hit_rate_avg"))) is not None]
    out_avgs = [v for r in selected if (v := opt_float(r.get("engine_output_tok_s_avg"))) is not None]
    queues = [float(v) for r in selected if (v := opt_int(r.get("engine_queue_depth_max"))) is not None]
    retr_vals = [v for r in selected if (v := opt_int(r.get("engine_retracted_delta"))) is not None]
    err_samples = sum(opt_int(r.get("error_samples")) or 0 for r in selected)

    by_node: dict[str, list[Mapping[str, Any]]] = {}
    for r in selected:
        nid = str(r.get("node_id") or "").strip()
        if nid:
            by_node.setdefault(nid, []).append(r)

    node_rows: list[dict[str, Any]] = []
    for nid in sorted(by_node):
        nrows = by_node[nid]
        nh_avg = [v for r in nrows if (v := opt_float(r.get("hbm_peak_pct_avg"))) is not None]
        nh_max = [v for r in nrows if (v := opt_float(r.get("hbm_peak_pct_max"))) is not None]
        nu_avg = [v for r in nrows if (v := opt_float(r.get("card_util_avg_pct_avg"))) is not None]
        nu_max = [v for r in nrows if (v := opt_float(r.get("card_util_avg_pct_max"))) is not None]
        nk_avg = [v for r in nrows if (v := opt_float(r.get("engine_kv_cache_usage_pct_avg"))) is not None]
        nk_max = [v for r in nrows if (v := opt_float(r.get("engine_kv_cache_usage_pct_max"))) is not None]
        nc_hit = [v for r in nrows if (v := opt_float(r.get("engine_cache_hit_rate_avg"))) is not None]
        no_avg = [v for r in nrows if (v := opt_float(r.get("engine_output_tok_s_avg"))) is not None]
        nq_max = [float(v) for r in nrows if (v := opt_int(r.get("engine_queue_depth_max"))) is not None]
        nr_ret = [v for r in nrows if (v := opt_int(r.get("engine_retracted_delta"))) is not None]
        n_err = sum(opt_int(r.get("error_samples")) or 0 for r in nrows)
        node_rows.append(
            sanitize_value(
                {
                    "node_id": nid,
                    "bucket_count": len(nrows),
                    "hbm_peak_pct_avg": _avg_opt(nh_avg),
                    "hbm_peak_pct_max": _max_opt(nh_max),
                    "card_util_avg_pct_avg": _avg_opt(nu_avg),
                    "card_util_avg_pct_max": _max_opt(nu_max),
                    "kv_cache_pct_avg": _avg_opt(nk_avg),
                    "kv_cache_pct_max": _max_opt(nk_max),
                    "cache_hit_rate_avg": _avg_opt(nc_hit, digits=4),
                    "engine_output_tok_s_avg": _avg_opt(no_avg),
                    "queue_depth_max": int(max(nq_max)) if nq_max else None,
                    "retracted_delta_total": sum(nr_ret) if nr_ret else None,
                    "error_samples": n_err,
                }
            )
        )

    return {
        "granularity": chosen_gran or None,
        "bucket_count": len(selected),
        "node_count": len(node_rows),
        "hbm_peak_pct_avg": _avg_opt(hbm_avgs),
        "hbm_peak_pct_max": _max_opt(hbm_maxs),
        "card_util_avg_pct_avg": _avg_opt(util_avgs),
        "card_util_avg_pct_max": _max_opt(util_maxs),
        "kv_cache_pct_avg": _avg_opt(kv_avgs),
        "kv_cache_pct_max": _max_opt(kv_maxs),
        "cache_hit_rate_avg": _avg_opt(hit_avgs, digits=4),
        "engine_output_tok_s_avg": _avg_opt(out_avgs),
        "queue_depth_max": int(max(queues)) if queues else None,
        "retracted_delta_total": sum(retr_vals) if retr_vals else None,
        "error_samples": err_samples,
        "nodes": node_rows,
    }


def _summarize_stage_metrics(stages: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    goodput_rps_vals: list[float] = []
    agg_tps_vals: list[float] = []
    cache_hits: list[float] = []
    spec_rates: list[float] = []
    slo_knee_rps: float | None = None
    slo_knee_goodput_rps: float | None = None
    empty_count = 0
    tag_leak_count = 0
    finish_len_count = 0
    ttft_120s_count = 0
    verdict_counts: Counter[str] = Counter()
    error_items: list[tuple[str, str]] = []
    stage_failures = 0

    for st in stages:
        st_status = str(st.get("status") or "").upper()
        gv = str(st.get("gate_verdict") or "").upper()
        if gv:
            verdict_counts[gv] += 1
        if st_status in {"FAILED", "ERROR", "ABORTED"}:
            stage_failures += 1
            code, layer = _extract_error_info(st.get("error"))
            error_items.append((code or st_status, layer))
        metrics = st.get("metrics") if isinstance(st.get("metrics"), Mapping) else {}
        extra = metrics.get("extra") if isinstance(metrics.get("extra"), Mapping) else {}

        tps = opt_float(metrics.get("agg_output_tps"))
        if tps is not None:
            agg_tps_vals.append(tps)
        goodput_obj = extra.get("goodput") if isinstance(extra.get("goodput"), Mapping) else {}
        gp = opt_float(goodput_obj.get("goodput_rps"))
        if gp is not None:
            goodput_rps_vals.append(gp)
        ch = opt_float(metrics.get("cache_hit_rate"))
        if ch is not None:
            cache_hits.append(ch)
        sr = opt_float(extra.get("spec_accept_rate"))
        if sr is not None:
            spec_rates.append(sr)
        empty_count += opt_int(metrics.get("empty_content_count")) or 0
        tag_leak_count += opt_int(metrics.get("tag_leak_count")) or 0
        finish_len_count += opt_int(metrics.get("finish_length_count")) or 0
        ttft_120s_count += opt_int(metrics.get("ttft_gt_120s_count")) or 0

        knee = extra.get("slo_knee_search")
        if isinstance(knee, Mapping) and str(knee.get("status") or "").lower() == "bracketed":
            kr = opt_float(knee.get("knee_request_rate_rps"))
            kg = opt_float(knee.get("max_goodput_rps"))
            if kr is not None and (slo_knee_rps is None or kr > slo_knee_rps):
                slo_knee_rps = kr
            if kg is not None and (slo_knee_goodput_rps is None or kg > slo_knee_goodput_rps):
                slo_knee_goodput_rps = kg

    return {
        "stage_failures": stage_failures,
        "verdict_counts": verdict_counts,
        "error_items": error_items,
        "agg_output_tps_peak": _max_opt(agg_tps_vals),
        "goodput_rps_peak": _max_opt(goodput_rps_vals, digits=3),
        "cache_hit_rate_avg": _avg_opt(cache_hits, digits=4),
        "spec_accept_rate_avg": _avg_opt(spec_rates, digits=4),
        "slo_knee_request_rate_rps": slo_knee_rps,
        "slo_knee_goodput_rps": slo_knee_goodput_rps,
        "empty_content_count": empty_count,
        "tag_leak_count": tag_leak_count,
        "finish_length_count": finish_len_count,
        "ttft_gt_120s_count": ttft_120s_count,
    }


def _scan_single_archive(
    tar_path: Path,
    *,
    verify_hashes: bool,
) -> dict[str, Any]:
    if not tar_path.is_file():
        raise FileNotFoundError(f"Mirror archive not found: {tar_path}")
    compressed_size = max(1, tar_path.stat().st_size)
    seen_paths: set[str] = set()
    file_hashes: dict[str, tuple[str, int]] = {}
    member_count = 0
    total_uncompressed = 0

    header: dict[str, Any] = {}
    manifest: dict[str, Any] = {}
    cluster_nodes: list[dict[str, Any]] = []
    cluster_services: list[dict[str, Any]] = []
    topology_changes: list[dict[str, Any]] = []
    instance_rows: list[dict[str, Any]] = []
    rollup_rows: list[dict[str, Any]] = []
    obs_events: list[dict[str, Any]] = []
    experiments: dict[str, dict[str, Any]] = {}
    runs: dict[str, dict[str, Any]] = {}
    envs: dict[str, dict[str, Any]] = {}
    studies: dict[str, dict[str, Any]] = {}

    with tarfile.open(tar_path, "r:gz") as tf:
        for member in tf:
            member_count += 1
            if member_count > MAX_TAR_MEMBERS:
                raise ValueError(f"Archive exceeds member limit ({MAX_TAR_MEMBERS}): {tar_path.name}")
            norm = _validate_tar_member(member)
            if norm is None:
                continue
            if norm in seen_paths:
                raise ValueError(f"Duplicate tar member path rejected: {norm!r}")
            seen_paths.add(norm)

            want_payload = (
                norm in {
                    "header.json",
                    "manifest.json",
                    "cluster_state/nodes.json",
                    "cluster_state/services.json",
                    "cluster_state/topology_changes.json",
                    "metrics/instance_metrics_summary.csv",
                    "metrics/node_telemetry_rollup.jsonl.gz",
                    "metrics/observability_events.jsonl.gz",
                }
                or (norm.startswith("experiments/") and norm.endswith(("/experiment.json", "/run.json", "/environment_snapshot.json")))
                or (norm.startswith("studies/") and norm.endswith("/study_bundle.json"))
            )
            digest, byte_len, raw = _stream_member_bytes(tf, member, store_bytes=want_payload)
            total_uncompressed += byte_len
            if total_uncompressed > MAX_TOTAL_UNCOMPRESSED_BYTES:
                raise ValueError(
                    f"Archive exceeds uncompressed limit ({MAX_TOTAL_UNCOMPRESSED_BYTES} bytes): {tar_path.name}"
                )
            if compressed_size > 0 and (total_uncompressed / compressed_size) > MAX_COMPRESSION_RATIO and total_uncompressed > 10 * 1024 * 1024:
                raise ValueError(
                    f"Archive compression ratio exceeds limit ({MAX_COMPRESSION_RATIO}x): {tar_path.name}"
                )
            file_hashes[norm] = (digest, byte_len)
            if not want_payload or raw is None:
                continue

            if norm == "header.json":
                obj = _decode_json_bytes(raw, norm)
                if isinstance(obj, dict):
                    header = obj
            elif norm == "manifest.json":
                obj = _decode_json_bytes(raw, norm)
                if isinstance(obj, dict):
                    manifest = obj
            elif norm == "cluster_state/nodes.json":
                obj = _decode_json_bytes(raw, norm)
                if isinstance(obj, list):
                    cluster_nodes = [_parse_cluster_node(n) for n in obj if isinstance(n, Mapping)]
            elif norm == "cluster_state/services.json":
                obj = _decode_json_bytes(raw, norm)
                if isinstance(obj, list):
                    cluster_services = [dict(s) for s in obj if isinstance(s, Mapping)]
            elif norm == "cluster_state/topology_changes.json":
                obj = _decode_json_bytes(raw, norm)
                if isinstance(obj, list):
                    topology_changes = [dict(e) for e in obj if isinstance(e, Mapping)]
            elif norm == "metrics/instance_metrics_summary.csv":
                instance_rows = _parse_instance_metrics_csv(raw)
            elif norm == "metrics/node_telemetry_rollup.jsonl.gz":
                rollup_rows.extend(_iter_gzip_jsonl(raw))
            elif norm == "metrics/observability_events.jsonl.gz":
                obs_events.extend(_iter_gzip_jsonl(raw))
            elif norm.startswith("experiments/") and norm.endswith("/experiment.json"):
                parts = norm.split("/")
                if len(parts) == 3:
                    payload = _decode_json_bytes(raw, norm)
                    if isinstance(payload, dict):
                        exp = payload.get("experiment") if isinstance(payload.get("experiment"), Mapping) else payload
                        exp_id = str(exp.get("experiment_id") or parts[1])
                        experiments[exp_id] = sanitize_value(
                            {
                                "experiment_id": exp_id,
                                "name": str(exp.get("name") or ""),
                                "status": str(exp.get("status") or "UNKNOWN").upper(),
                                "origin": str(exp.get("origin") or payload.get("origin") or "unknown"),
                                "created_at": str(exp.get("created_at") or ""),
                                "finished_at": str(exp.get("finished_at") or ""),
                            }
                        )
            elif norm.startswith("experiments/") and norm.endswith("/run.json"):
                parts = norm.split("/")
                if len(parts) == 5 and parts[2] == "runs":
                    payload = _decode_json_bytes(raw, norm)
                    if isinstance(payload, dict):
                        run = payload.get("run") if isinstance(payload.get("run"), Mapping) else payload
                        stages = payload.get("stages") if isinstance(payload.get("stages"), list) else []
                        run_id = str(run.get("run_id") or parts[3])
                        runs[run_id] = {
                            "run": dict(run),
                            "stages": [dict(s) for s in stages if isinstance(s, Mapping)],
                            "experiment_id": str(run.get("experiment_id") or parts[1]),
                        }
            elif norm.startswith("experiments/") and norm.endswith("/environment_snapshot.json"):
                parts = norm.split("/")
                if len(parts) == 5 and parts[2] == "runs":
                    payload = _decode_json_bytes(raw, norm)
                    if isinstance(payload, dict):
                        envs[parts[3]] = _compact_env_snapshot(payload)
            elif norm.startswith("studies/") and norm.endswith("/study_bundle.json"):
                parts = norm.split("/")
                if len(parts) == 3:
                    payload = _decode_json_bytes(raw, norm)
                    if isinstance(payload, dict) and isinstance(payload.get("study"), Mapping):
                        sid = str(payload["study"].get("study_id") or parts[1])
                        studies[sid] = payload

    if "header.json" not in seen_paths or not header:
        raise ValueError(f"Mirror archive missing required header.json: {tar_path.name}")
    if "manifest.json" not in seen_paths or not manifest:
        raise ValueError(f"Mirror archive missing required manifest.json: {tar_path.name}")
    header_schema = str(header.get("schema_version") or "")
    manifest_schema = str(manifest.get("schema_version") or "")
    if header_schema != MIRROR_SCHEMA_VERSION or manifest_schema != MIRROR_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported archive schema in {tar_path.name}: "
            f"header={header_schema!r}, manifest={manifest_schema!r}; expected {MIRROR_SCHEMA_VERSION!r}"
        )
    if verify_hashes:
        expected_header_sha = str(manifest.get("header_sha256") or "").lower()
        if not expected_header_sha:
            raise ValueError(f"manifest.json missing required header_sha256 in {tar_path.name}")
        if file_hashes["header.json"][0].lower() != expected_header_sha:
            raise ValueError(f"header_sha256 mismatch in {tar_path.name}")
        files_list = manifest.get("files")
        if not isinstance(files_list, list):
            raise ValueError(f"manifest.json missing required files list in {tar_path.name}")
        for entry in files_list:
            if not isinstance(entry, Mapping):
                raise ValueError(f"Invalid manifest file entry in {tar_path.name}")
            epath = str(entry.get("path") or "")
            esize = opt_int(entry.get("size"))
            esha = str(entry.get("sha256") or "").lower()
            if not epath or not esha:
                raise ValueError(f"Manifest entry missing path or sha256 in {tar_path.name}")
            actual = file_hashes.get(epath)
            if actual is None:
                raise ValueError(f"Manifest entry missing from archive: {epath!r} in {tar_path.name}")
            if actual[0].lower() != esha:
                raise ValueError(f"SHA-256 mismatch for {epath!r} in {tar_path.name}")
            if esize is not None and actual[1] != esize:
                raise ValueError(f"Size mismatch for {epath!r} in {tar_path.name}")

    return {
        "meta": sanitize_value(
            {
                "archive_name": tar_path.name,
                "export_id": str(manifest.get("export_id") or header.get("export_id") or ""),
                "bundle_label": str(header.get("bundle_label") or ""),
                "schema_version": MIRROR_SCHEMA_VERSION,
                "profile": str(header.get("profile") or ""),
                "domains": list(manifest.get("domains") or header.get("domains") or []),
                "generated_at": str(manifest.get("generated_at") or header.get("generated_at") or ""),
                "member_count": member_count,
                "integrity_verified": bool(verify_hashes),
            }
        ),
        "header": header,
        "manifest": manifest,
        "cluster_nodes": cluster_nodes,
        "cluster_services": cluster_services,
        "topology_changes": topology_changes,
        "instance_rows": instance_rows,
        "rollup_rows": rollup_rows,
        "obs_events": obs_events,
        "experiments": experiments,
        "runs": runs,
        "envs": envs,
        "studies": studies,
    }


_STUDY_METRIC_KEYS = (
    "goodput_tok_s_per_gpu",
    "agg_output_tps",
    "goodput_rps",
    "ttft_p50_ms",
    "ttft_p95_ms",
    "tpot_p95_ms",
    "hbm_peak_pct",
    "cache_hit_rate",
    "spec_accept_rate",
    "retracted_delta",
    "quality_pass_rate",
)


def _extract_arm_run_metrics(
    run_ids: Sequence[str],
    runs_by_id: Mapping[str, Mapping[str, Any]],
    env_by_run_id: Mapping[str, Mapping[str, Any]],
) -> dict[str, float | None]:
    buckets: dict[str, list[float]] = {k: [] for k in _STUDY_METRIC_KEYS}
    for rid in run_ids:
        item = runs_by_id.get(rid)
        if not isinstance(item, Mapping):
            continue
        run = item.get("run") if isinstance(item.get("run"), Mapping) else {}
        if str(run.get("status") or "").upper() not in {"COMPLETED", "SUCCEEDED"}:
            continue
        summary = run.get("summary") if isinstance(run.get("summary"), Mapping) else {}
        stages = item.get("stages") if isinstance(item.get("stages"), list) else []
        st_sum = _summarize_stage_metrics(stages)
        env = env_by_run_id.get(rid) if isinstance(env_by_run_id.get(rid), Mapping) else {}
        eff_cards = opt_int(env.get("effective_cards")) if env else None

        agg_tps = opt_float(summary.get("agg_output_tps"))
        if agg_tps is None:
            agg_tps = st_sum["agg_output_tps_peak"]
        gp_rps = st_sum["goodput_rps_peak"]
        ttft_p50 = opt_float(summary.get("ttft_p50_ms"))
        ttft_p95 = opt_float(summary.get("ttft_p95_ms"))
        tpot_p95 = opt_float(summary.get("tpot_p95_ms"))
        hbm_peak = opt_float(summary.get("hbm_peak_pct"))
        cache_hit = opt_float(summary.get("cache_hit_rate"))
        if cache_hit is None:
            cache_hit = st_sum["cache_hit_rate_avg"]
        spec_rate = st_sum["spec_accept_rate_avg"]
        retracted = opt_float(summary.get("retracted_delta"))
        q_rate = opt_float(summary.get("quality_pass_rate"))
        if q_rate is None:
            q_rate = opt_float(summary.get("intel_500_pass_rate"))
        gp_per_gpu = opt_float(summary.get("goodput_tok_s_per_gpu"))
        if gp_per_gpu is None and agg_tps is not None and eff_cards and eff_cards > 0:
            gp_per_gpu = round(agg_tps / eff_cards, 2)

        vals = {
            "goodput_tok_s_per_gpu": gp_per_gpu,
            "agg_output_tps": agg_tps,
            "goodput_rps": gp_rps,
            "ttft_p50_ms": ttft_p50,
            "ttft_p95_ms": ttft_p95,
            "tpot_p95_ms": tpot_p95,
            "hbm_peak_pct": hbm_peak,
            "cache_hit_rate": cache_hit,
            "spec_accept_rate": spec_rate,
            "retracted_delta": retracted,
            "quality_pass_rate": q_rate,
        }
        for k, v in vals.items():
            if v is not None:
                buckets[k].append(v)

    return {
        k: _avg_opt(vs, digits=(4 if k in {"cache_hit_rate", "spec_accept_rate", "quality_pass_rate"} else 2))
        for k, vs in buckets.items()
    }


def _extract_arm_metrics(
    arm: Mapping[str, Any],
    verdict_detail: Mapping[str, Any],
    linked_run_ids: Sequence[str],
    runs_by_id: Mapping[str, Mapping[str, Any]],
    env_by_run_id: Mapping[str, Mapping[str, Any]],
) -> dict[str, float | None]:
    scorecard = verdict_detail.get("scorecard") if isinstance(verdict_detail.get("scorecard"), Mapping) else {}
    primary = verdict_detail.get("metrics") if isinstance(verdict_detail.get("metrics"), Mapping) else {}
    secondary = scorecard.get("metrics") if isinstance(scorecard.get("metrics"), Mapping) else {}
    merged: dict[str, Any] = dict(secondary)
    merged.update(primary)

    run_avg = _extract_arm_run_metrics(linked_run_ids, runs_by_id, env_by_run_id) if linked_run_ids else {}
    out: dict[str, float | None] = {}
    for key in _STUDY_METRIC_KEYS:
        val = opt_float(merged.get(key))
        if val is None and key == "quality_pass_rate":
            val = opt_float(merged.get("intel_500_pass_rate"))
        if val is None:
            val = run_avg.get(key)
        out[key] = val
    return out


def _compute_pareto_optimal_ids(arms: Sequence[Mapping[str, Any]]) -> set[str]:
    """Identify non-dominated arms maximizing throughput and minimizing latency."""
    has_gp = any(opt_float((a.get("metrics") or {}).get("goodput_tok_s_per_gpu")) is not None for a in arms)
    y_key = "goodput_tok_s_per_gpu" if has_gp else "agg_output_tps"
    has_ttft = any(opt_float((a.get("metrics") or {}).get("ttft_p95_ms")) is not None for a in arms)
    x_key = "ttft_p95_ms" if has_ttft else "tpot_p95_ms"

    candidates: list[tuple[str, float, float]] = []
    for a in arms:
        verdict = str(a.get("verdict") or "").upper()
        comp = str(a.get("comparability") or "").upper()
        status = str(a.get("status") or "").upper()
        if verdict in {"FAIL_RED", "INCOMPARABLE"} or comp in {"INCOMPARABLE", "UNKNOWN_LEGACY"} or status == "FAILED":
            continue
        metrics = a.get("metrics") if isinstance(a.get("metrics"), Mapping) else {}
        xv = opt_float(metrics.get(x_key))
        yv = opt_float(metrics.get(y_key))
        if xv is not None and yv is not None:
            candidates.append((str(a["arm_id"]), xv, yv))

    frontier: set[str] = set()
    for aid, xi, yi in candidates:
        dominated = False
        for oid, xj, yj in candidates:
            if oid == aid:
                continue
            if xj <= xi and yj >= yi and (xj < xi or yj > yi):
                dominated = True
                break
        if not dominated:
            frontier.add(aid)
    return frontier


def _summarize_studies(
    studies_by_id: Mapping[str, Mapping[str, Any]],
    runs_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    env_by_run_id: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    runs_map = runs_by_id or {}
    envs_map = env_by_run_id or {}
    status_counts: Counter[str] = Counter()
    topology_counts: Counter[str] = Counter()
    verdict_counts: Counter[str] = Counter()
    pub_counts: Counter[str] = Counter()
    origin_counts: Counter[str] = Counter()
    total_arms = 0
    total_waivers = 0
    items: list[dict[str, Any]] = []

    for sid in sorted(studies_by_id):
        bundle = studies_by_id[sid]
        study = bundle.get("study") if isinstance(bundle.get("study"), Mapping) else {}
        tracks = bundle.get("tracks") if isinstance(bundle.get("tracks"), list) else []
        waves = bundle.get("waves") if isinstance(bundle.get("waves"), list) else []
        raw_arms = bundle.get("arms") if isinstance(bundle.get("arms"), list) else []
        raw_arm_runs = bundle.get("arm_runs") if isinstance(bundle.get("arm_runs"), list) else []
        raw_waivers = bundle.get("waivers") if isinstance(bundle.get("waivers"), list) else []

        track_map: dict[str, Mapping[str, Any]] = {
            str(t.get("track_id") or ""): t for t in tracks if isinstance(t, Mapping) and t.get("track_id")
        }
        wave_lookup: dict[str, dict[str, Any]] = {}
        for w in waves:
            if not isinstance(w, Mapping) or not w.get("wave_id"):
                continue
            tid = str(w.get("track_id") or "")
            tr = track_map.get(tid, {})
            wave_lookup[str(w["wave_id"])] = {
                "wave_no": opt_int(w.get("wave_no")),
                "wave_name": str(w.get("name") or ""),
                "track_id": tid,
                "track_name": str(tr.get("name") or ""),
            }

        arm_runs_map: dict[str, list[str]] = {}
        for ar in raw_arm_runs:
            if not isinstance(ar, Mapping):
                continue
            aid = str(ar.get("arm_id") or "")
            rid = str(ar.get("run_id") or "")
            is_active = ar.get("is_active", True)
            if aid and rid and bool(is_active):
                arm_runs_map.setdefault(aid, []).append(rid)

        waivers_by_arm: dict[str, list[str]] = {}
        study_waivers: list[str] = []
        for wv in raw_waivers:
            if not isinstance(wv, Mapping):
                continue
            wcode = str(wv.get("waiver_code") or wv.get("code") or "WAIVER")
            waid = str(wv.get("arm_id") or "").strip()
            if waid:
                waivers_by_arm.setdefault(waid, []).append(wcode)
            else:
                study_waivers.append(wcode)

        winner_raw = parse_json_field(study.get("winner_arm_ids") or study.get("winner_arm_ids_json"), [])
        winner_ids = {str(x) for x in winner_raw if x}
        pareto_axes = parse_json_field(study.get("pareto_axes") or study.get("pareto_axes_json"), [])
        routing_split = parse_json_field(
            study.get("routing_split_policy") or study.get("routing_split_policy_json"), {}
        )

        st = str(study.get("status") or "UNKNOWN").upper()
        tm = str(study.get("topology_mode") or "unknown")
        fv = str(study.get("final_verdict_type") or "PENDING").upper()
        ps = str(study.get("publication_status") or "UNSEALED").upper()
        org = str(study.get("origin") or "local")
        status_counts[st] += 1
        topology_counts[tm] += 1
        verdict_counts[fv] += 1
        pub_counts[ps] += 1
        origin_counts[org] += 1

        parsed_arms: list[dict[str, Any]] = []
        for idx, arm in enumerate(raw_arms, start=1):
            if not isinstance(arm, Mapping):
                continue
            aid = str(arm.get("arm_id") or f"{sid}-arm-{idx}")
            label = str(arm.get("label") or aid)
            role = str(arm.get("role") or "challenger").strip().lower()
            arm_status = str(arm.get("status") or "PENDING").upper()
            arm_verdict = str(arm.get("verdict") or "PENDING").upper()
            vd = parse_json_field(arm.get("verdict_detail") or arm.get("verdict_detail_json"), {})
            cli_params = parse_json_field(arm.get("cli_params") or arm.get("cli_params_json"), {})
            score_row = vd.get("scorecard") if isinstance(vd.get("scorecard"), Mapping) else {}
            comp = str(score_row.get("comparability") or vd.get("comparability") or "").strip().upper()
            if not comp:
                comp = "INCOMPARABLE" if arm_verdict == "INCOMPARABLE" else "COMPARABLE"
            linked_rids = arm_runs_map.get(aid, [])
            metrics = _extract_arm_metrics(arm, vd, linked_rids, runs_map, envs_map)
            wmeta = wave_lookup.get(str(arm.get("wave_id") or ""), {})
            arm_waivers = waivers_by_arm.get(aid, [])
            cli_dict = dict(cli_params) if isinstance(cli_params, Mapping) else {}
            cli_parts = [f"{k}={v}" for k, v in sorted(cli_dict.items()) if v not in (None, "")]
            cli_summary = ", ".join(cli_parts)
            if len(cli_summary) > 48:
                cli_summary = cli_summary[:47] + "…"
            parsed_arms.append(
                sanitize_value(
                    {
                        "arm_id": aid,
                        "label": label,
                        "role": role,
                        "status": arm_status,
                        "verdict": arm_verdict,
                        "comparability": comp,
                        "parent_arm_id": str(arm.get("parent_arm_id") or "") or None,
                        "engine": str(arm.get("engine") or ""),
                        "purpose": str(arm.get("purpose") or ""),
                        "expected_goal": str(arm.get("expected_goal") or ""),
                        "cli_params": cli_dict,
                        "cli_summary": cli_summary,
                        "wave_no": wmeta.get("wave_no"),
                        "wave_name": wmeta.get("wave_name") or "",
                        "track_name": wmeta.get("track_name") or "",
                        "run_ids": linked_rids,
                        "waivers": arm_waivers,
                        "is_winner": (aid in winner_ids) or (label in winner_ids),
                        "metrics": metrics,
                        "delta_vs_control_pct": {},
                        "is_pareto_optimal": False,
                    }
                )
            )

        control_arm = (
            next((a for a in parsed_arms if a["role"] == "control"), None)
            or next((a for a in parsed_arms if a["role"] == "quality_anchor"), None)
            or (parsed_arms[0] if parsed_arms else None)
        )
        baseline_arm_id = control_arm["arm_id"] if control_arm else None
        base_metrics = control_arm["metrics"] if control_arm else {}

        for a in parsed_arms:
            if a["arm_id"] == baseline_arm_id:
                continue
            deltas: dict[str, float | None] = {}
            for k in _STUDY_METRIC_KEYS:
                av = opt_float(a["metrics"].get(k))
                bv = opt_float(base_metrics.get(k))
                if av is not None and bv is not None and bv != 0.0:
                    deltas[k] = round((av - bv) / abs(bv) * 100.0, 2)
                else:
                    deltas[k] = None
            a["delta_vs_control_pct"] = deltas

        pareto_ids = _compute_pareto_optimal_ids(parsed_arms)
        for a in parsed_arms:
            a["is_pareto_optimal"] = a["arm_id"] in pareto_ids

        total_arms += len(parsed_arms)
        total_waivers += len(raw_waivers)
        items.append(
            sanitize_value(
                {
                    "study_id": sid,
                    "name": str(study.get("name") or sid),
                    "status": st,
                    "topology_mode": tm,
                    "final_verdict_type": fv,
                    "verdict_rationale": str(study.get("verdict_rationale") or ""),
                    "s4_verification_status": str(study.get("s4_verification_status") or "NOT_REQUIRED"),
                    "publication_status": ps,
                    "origin": org,
                    "baseline_arm_id": baseline_arm_id,
                    "winner_arm_ids": sorted(winner_ids),
                    "pareto_axes": list(pareto_axes) if isinstance(pareto_axes, list) else [],
                    "routing_split_policy": dict(routing_split) if isinstance(routing_split, Mapping) else {},
                    "study_waivers": study_waivers,
                    "arm_count": len(parsed_arms),
                    "waiver_count": len(raw_waivers),
                    "arms": parsed_arms,
                }
            )
        )

    return {
        "study_count": len(items),
        "total_arms": total_arms,
        "total_waivers": total_waivers,
        "status_counts": dict(sorted(status_counts.items())),
        "topology_mode_counts": dict(sorted(topology_counts.items())),
        "final_verdict_counts": dict(sorted(verdict_counts.items())),
        "publication_status_counts": dict(sorted(pub_counts.items())),
        "origin_counts": dict(sorted(origin_counts.items())),
        "studies": items,
    }


def parse_mirror_archives(
    paths: Sequence[Path],
    *,
    start_utc: datetime | None = None,
    end_utc: datetime | None = None,
    verify_hashes: bool = True,
) -> dict[str, Any]:
    """Stream-parse one or more inferbench.mirror.v2 tar.gz archives."""
    archives_meta: list[dict[str, Any]] = []
    experiments_by_id: dict[str, dict[str, Any]] = {}
    runs_by_id: dict[str, dict[str, Any]] = {}
    env_by_run_id: dict[str, dict[str, Any]] = {}
    studies_by_id: dict[str, dict[str, Any]] = {}
    cluster_nodes_map: dict[str, dict[str, Any]] = {}
    cluster_services_map: dict[str, dict[str, Any]] = {}
    topology_changes_in_win: list[dict[str, Any]] = []
    obs_severity_counts: Counter[str] = Counter()
    obs_event_type_counts: Counter[str] = Counter()
    instance_rows_all: list[dict[str, Any]] = []
    rollup_rows_all: list[dict[str, Any]] = []
    warnings: list[str] = []

    for tar_path in paths:
        parsed = _scan_single_archive(tar_path, verify_hashes=verify_hashes)
        meta = parsed["meta"]
        archives_meta.append(meta)
        for node in parsed["cluster_nodes"]:
            if node["node_id"]:
                cluster_nodes_map[node["node_id"]] = node
        for svc in parsed["cluster_services"]:
            sid = str(svc.get("service_id") or "")
            if sid:
                cluster_services_map[sid] = svc
        for chg in parsed["topology_changes"]:
            ts = str(chg.get("ts") or "")
            if not (start_utc and end_utc) or in_window(ts, start_utc, end_utc):
                topology_changes_in_win.append(chg)
        for ev in parsed["obs_events"]:
            if not dt_in_window(ns_to_utc_dt(ev.get("ts_ns")), start_utc, end_utc):
                continue
            obs_severity_counts[str(ev.get("severity") or "info").lower()] += 1
            obs_event_type_counts[str(ev.get("event_type") or "unknown")] += 1
        instance_rows_all.extend(parsed["instance_rows"])
        rollup_rows_all.extend(parsed["rollup_rows"])
        experiments_by_id.update(parsed["experiments"])
        runs_by_id.update(parsed["runs"])
        env_by_run_id.update(parsed["envs"])
        studies_by_id.update(parsed["studies"])

    status_counts: Counter[str] = Counter()
    origin_counts: Counter[str] = Counter()
    engine_counts: Counter[str] = Counter()
    load_mode_counts: Counter[str] = Counter()
    error_codes: Counter[str] = Counter()
    error_layers: Counter[str] = Counter()
    verdict_counts: Counter[str] = Counter()
    semantic_scope_counts: Counter[str] = Counter()
    models_seen: set[str] = set()
    vendors_seen: Counter[str] = Counter()
    observed_nodes: dict[str, dict[str, Any]] = dict(cluster_nodes_map)
    for node in cluster_nodes_map.values():
        vendors_seen[node["vendor"]] += 1
    for svc in cluster_services_map.values():
        for m in parse_json_field(svc.get("models"), []):
            if m:
                models_seen.add(str(m))

    hbm_peaks: list[float] = []
    cache_hits: list[float] = []
    spec_rates: list[float] = []
    agg_tps_vals: list[float] = []
    tok_s_per_card_vals: list[float] = []
    goodput_rps_vals: list[float] = []
    slo_knee_vals: list[float] = []
    slo_knee_gp_vals: list[float] = []
    bench_card_hours = 0.0
    bench_card_hours_runs = 0
    total_empty_content = 0
    total_tag_leak = 0
    total_finish_len = 0
    total_ttft_120s = 0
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
        sem_scope = str(summary.get("semantic_scope") or "").strip().lower()
        if sem_scope:
            semantic_scope_counts[sem_scope] += 1
        ov = str(summary.get("overall_verdict") or "").upper()
        if ov:
            verdict_counts[ov] += 1
        if summary.get("model"):
            models_seen.add(str(summary["model"]))

        st_sum = _summarize_stage_metrics(stages)
        for gv, cnt in st_sum["verdict_counts"].items():
            verdict_counts[gv] += cnt
        for code, layer in st_sum["error_items"]:
            error_codes[code] += 1
            error_layers[layer] += 1
        total_empty_content += st_sum["empty_content_count"]
        total_tag_leak += st_sum["tag_leak_count"]
        total_finish_len += st_sum["finish_length_count"]
        total_ttft_120s += st_sum["ttft_gt_120s_count"]

        agg_tps = opt_float(summary.get("agg_output_tps"))
        if agg_tps is None:
            agg_tps = st_sum["agg_output_tps_peak"]
        goodput_rps = st_sum["goodput_rps_peak"]
        slo_knee_rps = st_sum["slo_knee_request_rate_rps"]
        slo_knee_gp = st_sum["slo_knee_goodput_rps"]
        cache_hit = opt_float(summary.get("cache_hit_rate")) or st_sum["cache_hit_rate_avg"]
        spec_rate = st_sum["spec_accept_rate_avg"]
        ttft_p50 = opt_float(summary.get("ttft_p50_ms"))
        ttft_p95 = opt_float(summary.get("ttft_p95_ms"))
        tpot_p95 = opt_float(summary.get("tpot_p95_ms"))
        hbm_peak = opt_float(summary.get("hbm_peak_pct"))
        hbm_live = opt_float(summary.get("hbm_live_pct"))
        retracted_delta = opt_int(summary.get("retracted_delta"))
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

        tok_s_per_card = round(agg_tps / effective_cards, 2) if agg_tps is not None and effective_cards > 0 else None
        if agg_tps is not None:
            agg_tps_vals.append(agg_tps)
        if tok_s_per_card is not None:
            tok_s_per_card_vals.append(tok_s_per_card)
        if goodput_rps is not None:
            goodput_rps_vals.append(goodput_rps)
        if slo_knee_rps is not None:
            slo_knee_vals.append(slo_knee_rps)
        if slo_knee_gp is not None:
            slo_knee_gp_vals.append(slo_knee_gp)
        if hbm_peak is not None:
            hbm_peaks.append(hbm_peak)
        if cache_hit is not None:
            cache_hits.append(cache_hit)
        if spec_rate is not None:
            spec_rates.append(spec_rate)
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
                    "overall_verdict": ov or None,
                    "semantic_scope": sem_scope or None,
                    "atomic_semantic_passed": summary.get("atomic_semantic_passed"),
                    "ignore_acceptance_criteria": bool(summary.get("ignore_acceptance_criteria", False)),
                    "telemetry_level": str(summary.get("telemetry_level") or ""),
                    "engine": engine,
                    "load_mode": load_mode,
                    "started_at": str(run.get("started_at") or ""),
                    "ended_at": str(run.get("ended_at") or ""),
                    "duration_hours": round(dur_h, 3) if dur_h is not None else None,
                    "stage_count": len(stages),
                    "stage_failures": st_sum["stage_failures"],
                    "agg_output_tps": agg_tps,
                    "goodput_rps": goodput_rps,
                    "tok_s_per_card": tok_s_per_card,
                    "effective_cards": effective_cards or None,
                    "card_basis": card_basis,
                    "slo_knee_request_rate_rps": slo_knee_rps,
                    "slo_knee_goodput_rps": slo_knee_gp,
                    "cache_hit_rate": cache_hit,
                    "spec_accept_rate": spec_rate,
                    "ttft_p50_ms": ttft_p50,
                    "ttft_p95_ms": ttft_p95,
                    "tpot_p95_ms": tpot_p95,
                    "hbm_peak_pct": hbm_peak,
                    "hbm_live_pct": hbm_live,
                    "retracted_delta": retracted_delta,
                    "env_snapshot": ({k: v for k, v in env_meta.items() if k != "nodes"} if env_meta else None),
                }
            )
        )

    instance_summary = _summarize_instance_metrics(instance_rows_all)
    rollup_summary = _summarize_rollup_rows(rollup_rows_all, start_utc=start_utc, end_utc=end_utc)
    studies_summary = _summarize_studies(studies_by_id, runs_by_id, env_by_run_id)

    pool_nodes = list(cluster_nodes_map.values())
    pool_online = sum(1 for n in pool_nodes if n["status"] == "online")
    pool_cards = sum(int(n["card_count"]) for n in pool_nodes)
    pool_hbm = sum(float(n["total_hbm_gib"] or 0.0) for n in pool_nodes)
    pool_versions = dict(sorted(Counter(n["agent_version"] for n in pool_nodes if n["agent_version"]).items()))
    vendor_buckets: dict[str, dict[str, Any]] = {}
    for n in pool_nodes:
        vname = str(n.get("vendor") or "unknown")
        vb = vendor_buckets.setdefault(
            vname,
            {"vendor": vname, "node_count": 0, "online_nodes": 0, "total_cards": 0, "online_cards": 0, "_hbm": 0.0},
        )
        cc = int(n.get("card_count") or 0)
        is_on = n.get("status") == "online"
        vb["node_count"] += 1
        vb["total_cards"] += cc
        if is_on:
            vb["online_nodes"] += 1
            vb["online_cards"] += cc
        vb["_hbm"] += float(n.get("total_hbm_gib") or 0.0)
    by_vendor = [
        {
            "vendor": vb["vendor"],
            "node_count": vb["node_count"],
            "online_nodes": vb["online_nodes"],
            "total_cards": vb["total_cards"],
            "online_cards": vb["online_cards"],
            "total_hbm_gib": round(vb["_hbm"], 2) if vb["_hbm"] > 0 else None,
        }
        for vb in (vendor_buckets[k] for k in sorted(vendor_buckets))
    ]

    observed_total_cards = sum(int(n.get("card_count") or 0) for n in observed_nodes.values())
    observed_total_hbm_gib = sum(float(n.get("total_hbm_gib") or 0.0) for n in observed_nodes.values())

    pool_scope = "mirror_cluster_state" if pool_nodes else ("observed_in_mirrors" if observed_nodes else "unavailable")
    best_goodput_per_gpu = instance_summary["exclusive_goodput_tok_s_per_gpu_peak"]
    best_out_per_gpu = (
        instance_summary["exclusive_output_tok_s_per_gpu_peak"]
        if instance_summary["exclusive_output_tok_s_per_gpu_peak"] is not None
        else _max_opt(tok_s_per_card_vals)
    )

    compute_output = sanitize_value(
        {
            "pool_scope": pool_scope,
            "pool_node_count": len(pool_nodes) if pool_nodes else None,
            "pool_online_nodes": pool_online if pool_nodes else None,
            "pool_total_cards": pool_cards if pool_nodes else None,
            "pool_total_hbm_gib": round(pool_hbm, 2) if pool_hbm > 0 else None,
            "observed_node_count": len(observed_nodes),
            "observed_total_cards": observed_total_cards,
            "observed_total_hbm_gib": round(observed_total_hbm_gib, 2) if observed_total_hbm_gib > 0 else None,
            "bench_card_hours_measured": round(bench_card_hours, 2) if bench_card_hours_runs else None,
            "bench_card_hours_run_count": bench_card_hours_runs,
            "peak_agg_output_tps": _max_opt(agg_tps_vals),
            "peak_tok_s_per_card": best_out_per_gpu,
            "peak_goodput_tok_s_per_card": best_goodput_per_gpu,
            "peak_goodput_rps": _max_opt(goodput_rps_vals, digits=3),
            "best_slo_knee_request_rate_rps": _max_opt(slo_knee_vals),
            "best_slo_knee_goodput_rps": _max_opt(slo_knee_gp_vals, digits=3),
            "avg_hbm_peak_pct": _avg_opt(hbm_peaks) if hbm_peaks else rollup_summary["hbm_peak_pct_avg"],
            "avg_cache_hit_rate": (
                _avg_opt(cache_hits, digits=4) if cache_hits else rollup_summary["cache_hit_rate_avg"]
            ),
            "avg_spec_accept_rate": (
                instance_summary["avg_spec_accept_rate"]
                if instance_summary["avg_spec_accept_rate"] is not None
                else _avg_opt(spec_rates, digits=4)
            ),
            "pool_daily_token_formula": "online_cards * measured_goodput_tok_s_per_card * 86400 * target_utilization",
        }
    )

    total_runs = len(run_rows)
    completed_runs = status_counts.get("COMPLETED", 0) + status_counts.get("SUCCEEDED", 0)
    return {
        "source_tag": "离线镜像实测",
        "archives": archives_meta,
        "cluster_state": {
            "node_count": len(pool_nodes),
            "online_nodes": pool_online,
            "service_count": len(cluster_services_map),
            "total_cards": pool_cards,
            "agent_versions": pool_versions,
            "by_vendor": by_vendor,
            "topology_change_count": len(topology_changes_in_win),
            "observability_events_by_severity": dict(sorted(obs_severity_counts.items())),
            "top_observability_event_types": [
                {"event_type": k, "count": v} for k, v in obs_event_type_counts.most_common(10)
            ],
        },
        "instance_metrics": instance_summary,
        "telemetry_rollup": rollup_summary,
        "studies": studies_summary,
        "experiment_count": len({r["experiment_id"] for r in run_rows}),
        "run_count": total_runs,
        "skipped_out_of_window": skipped_out_of_window,
        "success_rate": round(completed_runs / total_runs, 4) if total_runs else None,
        "status_counts": dict(sorted(status_counts.items())),
        "origin_counts": dict(sorted(origin_counts.items())),
        "engine_counts": dict(sorted(engine_counts.items())),
        "load_mode_counts": dict(sorted(load_mode_counts.items())),
        "semantic_scope_counts": dict(sorted(semantic_scope_counts.items())),
        "gate_verdict_counts": dict(sorted(verdict_counts.items())),
        "quality_anomaly_counts": {
            "empty_content_count": total_empty_content,
            "tag_leak_count": total_tag_leak,
            "finish_length_count": total_finish_len,
            "ttft_gt_120s_count": total_ttft_120s,
        },
        "error_layer_counts": dict(sorted(error_layers.items())),
        "top_error_codes": [{"code": k, "count": v} for k, v in error_codes.most_common(10)],
        "models_seen": sorted(models_seen),
        "vendors_seen": dict(sorted(vendors_seen.items())),
        "env_snapshot_coverage": sum(1 for r in run_rows if r.get("env_snapshot")),
        "compute_output": compute_output,
        "runs": run_rows,
        "warnings": warnings,
    }


def empty_mirrors_summary() -> dict[str, Any]:
    """Return a schema-complete empty mirrors summary when no archive is supplied."""
    return {
        "source_tag": "离线镜像实测",
        "archives": [],
        "cluster_state": {
            "node_count": 0,
            "online_nodes": 0,
            "service_count": 0,
            "total_cards": 0,
            "agent_versions": {},
            "by_vendor": [],
            "topology_change_count": 0,
            "observability_events_by_severity": {},
            "top_observability_event_types": [],
        },
        "instance_metrics": _summarize_instance_metrics(()),
        "telemetry_rollup": _summarize_rollup_rows((), start_utc=None, end_utc=None),
        "studies": _summarize_studies({}, {}, {}),
        "experiment_count": 0,
        "run_count": 0,
        "skipped_out_of_window": 0,
        "success_rate": None,
        "status_counts": {},
        "origin_counts": {},
        "engine_counts": {},
        "load_mode_counts": {},
        "semantic_scope_counts": {},
        "gate_verdict_counts": {},
        "quality_anomaly_counts": {
            "empty_content_count": 0,
            "tag_leak_count": 0,
            "finish_length_count": 0,
            "ttft_gt_120s_count": 0,
        },
        "error_layer_counts": {},
        "top_error_codes": [],
        "models_seen": [],
        "vendors_seen": {},
        "env_snapshot_coverage": 0,
        "compute_output": {
            "pool_scope": "unavailable",
            "pool_node_count": None,
            "pool_online_nodes": None,
            "pool_total_cards": None,
            "pool_total_hbm_gib": None,
            "observed_node_count": 0,
            "observed_total_cards": 0,
            "observed_total_hbm_gib": None,
            "bench_card_hours_measured": None,
            "bench_card_hours_run_count": 0,
            "peak_agg_output_tps": None,
            "peak_tok_s_per_card": None,
            "peak_goodput_tok_s_per_card": None,
            "peak_goodput_rps": None,
            "best_slo_knee_request_rate_rps": None,
            "best_slo_knee_goodput_rps": None,
            "avg_hbm_peak_pct": None,
            "avg_cache_hit_rate": None,
            "avg_spec_accept_rate": None,
            "pool_daily_token_formula": "online_cards * measured_goodput_tok_s_per_card * 86400 * target_utilization",
        },
        "runs": [],
        "warnings": [],
    }
