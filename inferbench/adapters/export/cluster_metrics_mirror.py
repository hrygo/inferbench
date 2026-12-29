"""Cluster state snapshot & streaming per-instance high-dimensional metrics engine (mirror.v2)."""

from __future__ import annotations

import gzip
import json
import urllib.parse
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from inferbench.adapters.export.cluster_metrics_io import (
    SUMMARY_CSV_COLUMNS,
    _nearest_progress,
    _opt_float,
    _opt_int,
    write_summary_csv,
)
from inferbench.adapters.export.cluster_metrics_io import (
    _project_series_point as _project_series_point,
)
from inferbench.adapters.export.cluster_metrics_io import (
    collect_cluster_state_payload as collect_cluster_state_payload,
)
from inferbench.adapters.export.cluster_metrics_io import (
    compute_metrics_coverage as compute_metrics_coverage,
)
from inferbench.adapters.export.cluster_metrics_io import (
    downsample_instance_series as downsample_instance_series,
)
from inferbench.adapters.export.cluster_metrics_io import (
    iter_series_tuples_from_wide_gz as iter_series_tuples_from_wide_gz,
)
from inferbench.adapters.export.cluster_metrics_io import (
    query_series_from_wide_gz as query_series_from_wide_gz,
)
from inferbench.adapters.export.cluster_metrics_io import (
    read_summary_csv as read_summary_csv,
)

_NS_PER_SEC = 1_000_000_000
_OWNERSHIP_RANK = {"exclusive": 0, "shared": 1, "node_fallback": 2}

WIDE_SCHEMA_DOC: dict[str, Any] = {
    "schema_version": "inferbench.mirror.v2.metrics",
    "wide_file": "metrics/instance_metrics_wide.jsonl.gz",
    "summary_file": "metrics/instance_metrics_summary.csv",
    "group_by": ["service_id", "role", "instance_id", "node_id"],
    "ownership_precedence_single_point": ["exclusive", "shared", "node_fallback"],
    "ownership_degradation_window": ["node_fallback", "shared", "exclusive"],
    "summary_columns": list(SUMMARY_CSV_COLUMNS),
}


def _safe_json(raw: Any, fallback: Any) -> Any:
    if raw is None:
        return fallback
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except (TypeError, ValueError):
        return fallback


def _ts_ns_to_iso(ts_ns: int) -> str:
    return datetime.fromtimestamp(ts_ns / _NS_PER_SEC, tz=timezone.utc).isoformat(timespec="seconds")


def classify_point_card_ownership(
    target_devices: Sequence[int],
    peer_device_sets: Sequence[Sequence[int]],
) -> str:
    """Single-point card_ownership precedence: exclusive > shared > node_fallback."""
    dev_set = {int(d) for d in target_devices if isinstance(d, int) or str(d).isdigit()}
    if not dev_set:
        return "node_fallback"
    for peer in peer_device_sets:
        peer_set = {int(d) for d in peer if isinstance(d, int) or str(d).isdigit()}
        if dev_set & peer_set:
            return "shared"
    return "exclusive"


def degrade_window_ownership(ownerships: Sequence[str]) -> str:
    """Most-conservative window-level card_ownership: node_fallback > shared > exclusive."""
    if not ownerships:
        return "node_fallback"
    return max(ownerships, key=lambda k: _OWNERSHIP_RANK.get(k, 2))


def compute_window_latency_ms(
    prev_sum_s: float | None,
    prev_count: int | None,
    curr_sum_s: float | None,
    curr_count: int | None,
    *,
    dt_sec: float | None,
    max_rate_gap_sec: float = 120.0,
) -> float | None:
    """Window-diffed latency in ms; strictly None on first sample, gap, reset, or zero count."""
    if (
        prev_sum_s is None
        or prev_count is None
        or curr_sum_s is None
        or curr_count is None
        or dt_sec is None
        or dt_sec <= 0.0
        or dt_sec > max_rate_gap_sec
    ):
        return None
    sum_delta = float(curr_sum_s) - float(prev_sum_s)
    count_delta = int(curr_count) - int(prev_count)
    if sum_delta < 0.0 or count_delta <= 0:
        return None
    return round((sum_delta / count_delta) * 1000.0, 3)


def _parse_bucket_list(raw: Any) -> list[tuple[float | str, float]] | None:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return None
    finite: dict[float, float] = {}
    inf_val: float | None = None
    for item in raw:
        if not isinstance(item, Sequence) or isinstance(item, (str, bytes)) or len(item) != 2:
            continue
        bound_raw, cnt_raw = item[0], item[1]
        try:
            cnt = float(cnt_raw)
        except (TypeError, ValueError):
            continue
        if cnt != cnt or cnt < 0.0:
            continue
        if isinstance(bound_raw, str) and bound_raw.strip().lower() in ("+inf", "inf"):
            inf_val = cnt
        else:
            try:
                b = float(bound_raw)
            except (TypeError, ValueError):
                continue
            if b != b or b < 0.0:
                continue
            if b == float("inf"):
                inf_val = cnt
            else:
                finite[round(b, 9)] = cnt
    if not finite:
        return None
    out: list[tuple[float | str, float]] = [(k, finite[k]) for k in sorted(finite)]
    if inf_val is not None:
        out.append(("+Inf", inf_val))
    return out if len(out) >= 2 else None


def _compute_bucket_step_deltas(
    prev_buckets: Sequence[Sequence[Any]] | None,
    curr_buckets: Sequence[Sequence[Any]] | None,
) -> tuple[list[tuple[float | str, float]] | None, str]:
    """Compute cumulative bucket deltas for one transition; return (deltas, status)."""
    prev_parsed = _parse_bucket_list(prev_buckets)
    curr_parsed = _parse_bucket_list(curr_buckets)
    if not prev_parsed or not curr_parsed:
        return None, "invalid"
    prev_map = dict(prev_parsed)
    curr_keys = {b for b, _ in curr_parsed}
    if curr_keys != set(prev_map):
        return None, "schema_mismatch"
    deltas: list[tuple[float | str, float]] = []
    last_cum = 0.0
    for bound, curr_cnt in curr_parsed:
        diff = curr_cnt - prev_map[bound]
        if diff < -1e-9:
            return None, "reset"
        clean_diff = max(last_cum, max(0.0, diff))
        last_cum = clean_diff
        deltas.append((bound, clean_diff))
    if len(deltas) < 2:
        return None, "invalid"
    return deltas, "ok"


def _quantile_from_cumulative_deltas_ms(
    deltas: Sequence[tuple[float | str, float]],
    *,
    quantile: float = 0.95,
) -> float | None:
    """Prometheus histogram_quantile linear interpolation over cumulative bucket deltas (in ms)."""
    if len(deltas) < 2:
        return None
    total_reqs = deltas[-1][1]
    if total_reqs <= 0.0:
        return None
    q = max(0.0, min(1.0, float(quantile)))
    rank = q * total_reqs
    finite_bounds = [float(b) for b, _ in deltas if isinstance(b, (int, float))]
    if not finite_bounds:
        return None
    for idx, (bound, cum_cnt) in enumerate(deltas):
        if cum_cnt >= rank - 1e-12:
            if bound == "+Inf":
                return round(finite_bounds[-1] * 1000.0, 3)
            upper = float(bound)
            lower = 0.0 if idx == 0 else float(deltas[idx - 1][0])
            prev_cum = 0.0 if idx == 0 else deltas[idx - 1][1]
            bucket_count = cum_cnt - prev_cum
            if bucket_count <= 0.0:
                return round(upper * 1000.0, 3)
            frac = max(0.0, min(1.0, (rank - prev_cum) / bucket_count))
            return round((lower + (upper - lower) * frac) * 1000.0, 3)
    return round(finite_bounds[-1] * 1000.0, 3)


def compute_window_histogram_quantile_ms(
    prev_buckets: Sequence[Sequence[Any]] | None,
    curr_buckets: Sequence[Sequence[Any]] | None,
    *,
    quantile: float = 0.95,
    dt_sec: float | None = None,
    max_rate_gap_sec: float | None = 120.0,
) -> float | None:
    """Prometheus histogram_quantile linear interpolation over cumulative bucket deltas (in ms)."""
    if dt_sec is not None:
        if dt_sec <= 0.0:
            return None
        if max_rate_gap_sec is not None and dt_sec > max_rate_gap_sec:
            return None
    deltas, status = _compute_bucket_step_deltas(prev_buckets, curr_buckets)
    if status != "ok" or not deltas:
        return None
    return _quantile_from_cumulative_deltas_ms(deltas, quantile=quantile)


def compute_counter_delta_and_rate(
    prev_val: int | None,
    curr_val: int | None,
    *,
    dt_sec: float | None,
    max_rate_gap_sec: float = 120.0,
) -> tuple[int | None, float | None]:
    """Compute (delta, rate_per_sec); strictly None on first sample, counter reset, or gap."""
    if prev_val is None or curr_val is None:
        return None, None
    delta = int(curr_val) - int(prev_val)
    if delta < 0:
        return None, None
    if dt_sec is None or dt_sec <= 0.0 or dt_sec > max_rate_gap_sec:
        return delta, None
    return delta, round(delta / dt_sec, 4)


def compute_spec_accept_rate(
    prev_draft: int | None,
    curr_draft: int | None,
    prev_accepted: int | None,
    curr_accepted: int | None,
    *,
    dt_sec: float | None,
    max_rate_gap_sec: float = 120.0,
) -> float | None:
    """Window-diffed speculative accept rate; None on first sample, gap, reset, or draft_delta <= 0."""
    if (
        prev_draft is None
        or curr_draft is None
        or prev_accepted is None
        or curr_accepted is None
        or dt_sec is None
        or dt_sec <= 0.0
        or dt_sec > max_rate_gap_sec
    ):
        return None
    draft_delta = int(curr_draft) - int(prev_draft)
    accepted_delta = int(curr_accepted) - int(prev_accepted)
    if draft_delta <= 0 or accepted_delta < 0:
        return None
    return round(min(1.0, accepted_delta / draft_delta), 4)


def _parse_metrics_endpoint(raw_url: str) -> tuple[str, int | None, str] | None:
    """Normalize endpoint into (lowercase_host, port, normalized_path) without urlsplit scheme trap."""
    text = str(raw_url or "").strip()
    if not text:
        return None
    candidate = text if "://" in text else f"metrics://{text}"
    try:
        parsed = urllib.parse.urlsplit(candidate)
        port = parsed.port
    except ValueError:
        return None
    host = (parsed.hostname or "").strip().lower()
    if not host and port is None:
        return None
    scheme_low = parsed.scheme.lower()
    if port is None:
        port = 443 if scheme_low == "https" else (80 if scheme_low == "http" else None)
    path = (parsed.path or "/metrics").rstrip("/") or "/metrics"
    return (host, port, path)


def _match_per_instance(
    per_instance_list: Sequence[Mapping[str, Any]],
    metrics_urls: Sequence[str],
    *,
    instance_id: str = "",
    node_member_count: int = 1,
    member_port_counts: Mapping[tuple[int, str], int] | None = None,
) -> Mapping[str, Any] | None:
    """Four-level deterministic attribution from scraped per_instance rows to topology service_member."""
    if not per_instance_list:
        return None
    valid_entries = [item for item in per_instance_list if isinstance(item, Mapping)]
    if not valid_entries:
        return None

    # Level 1: Explicit instance_id match when present on scraped entry.
    if instance_id:
        for item in valid_entries:
            entry_inst = str(item.get("instance_id") or "").strip()
            if entry_inst and entry_inst == instance_id:
                return item

    # Raw exact string fast path
    wanted_raw = {str(u).strip() for u in metrics_urls if str(u).strip()}
    if wanted_raw:
        for item in valid_entries:
            if str(item.get("metrics_url") or "").strip() in wanted_raw:
                return item

    # Level 2: Normalized (host, port, path) match (handles scheme / trailing-slash / IPv6 differences).
    wanted_parsed = [ep for u in wanted_raw if (ep := _parse_metrics_endpoint(u)) is not None]
    wanted_triples = set(wanted_parsed)
    entry_parsed: list[tuple[Mapping[str, Any], tuple[str, int | None, str] | None]] = [
        (item, _parse_metrics_endpoint(str(item.get("metrics_url") or "")))
        for item in valid_entries
    ]
    if wanted_triples:
        for item, ep in entry_parsed:
            if ep is not None and ep in wanted_triples:
                return item

    # Level 3: Same-node unambiguous (port, path) binding (127.0.0.1:<port> <-> <host-or-pod-ip>:<port> / redacted IP).
    # Strictly refused whenever >=2 containers on the same node share the same container port!
    sample_port_counts: Counter[tuple[int, str]] = Counter()
    for _item, ep in entry_parsed:
        if ep is not None and ep[1] is not None:
            sample_port_counts[(ep[1], ep[2])] += 1

    wanted_ports = {(ep[1], ep[2]) for ep in wanted_parsed if ep[1] is not None}
    for port_key in wanted_ports:
        mem_cnt = (member_port_counts or {}).get(port_key, 1)
        if mem_cnt == 1 and sample_port_counts.get(port_key, 0) == 1:
            for item, ep in entry_parsed:
                if ep is not None and ep[1] is not None and (ep[1], ep[2]) == port_key:
                    return item

    # Level 4: Single-member node + single scraped endpoint historical DB safety fallback
    # (only when ports do not contradict each other).
    if node_member_count == 1 and len(entry_parsed) == 1:
        only_item, only_ep = entry_parsed[0]
        only_port = only_ep[1] if only_ep is not None else None
        member_ports = {ep[1] for ep in wanted_parsed if ep[1] is not None}
        if not member_ports or only_port is None or only_port in member_ports:
            return only_item

    return None


@dataclass
class _InstanceState:
    prev_ts_ns: int | None = None
    prev_prompt: int | None = None
    prev_gen: int | None = None
    prev_cached: int | None = None
    prev_draft: int | None = None
    prev_accepted: int | None = None
    prev_ttft_sum: float | None = None
    prev_ttft_cnt: int | None = None
    prev_tpot_sum: float | None = None
    prev_tpot_cnt: int | None = None
    prev_ttft_buckets: Sequence[Sequence[Any]] | None = None
    prev_ttft_buckets_ts_ns: int | None = None
    prev_tpot_buckets: Sequence[Sequence[Any]] | None = None
    prev_tpot_buckets_ts_ns: int | None = None
    prev_retracted: int | None = None


@dataclass
class _SummaryAccumulator:
    service_id: str
    service_name: str
    instance_id: str
    node_id: str
    role: str
    model: str = ""
    engine: str = ""
    card_count: int = 0
    ownerships: set[str] = field(default_factory=set)
    window_start_ns: int = 0
    window_end_ns: int = 0
    prompt_tokens_total: int | None = None
    generation_tokens_total: int | None = None
    cached_tokens_total: int | None = None
    total_tokens_total: int | None = None
    input_rates: list[float] = field(default_factory=list)
    output_rates: list[float] = field(default_factory=list)
    output_per_gpu_rates: list[float] = field(default_factory=list)
    goodput_per_gpu_rates: list[float] = field(default_factory=list)
    spec_rates: list[float] = field(default_factory=list)
    hbm_used_peak: float | None = None
    hbm_pcts: list[float] = field(default_factory=list)
    kv_pct_peak: float | None = None
    ttft_p50s: list[float] = field(default_factory=list)
    ttft_p95s: list[float] = field(default_factory=list)
    tpot_p95s: list[float] = field(default_factory=list)
    eng_ttft_p95s: list[float] = field(default_factory=list)
    eng_tpot_p95s: list[float] = field(default_factory=list)
    ttft_delta_buckets: dict[float | str, float] | None = None
    ttft_bucket_schema_changed: bool = False
    tpot_delta_buckets: dict[float | str, float] | None = None
    tpot_bucket_schema_changed: bool = False
    eng_ttft_avgs: list[float] = field(default_factory=list)
    eng_tpot_avgs: list[float] = field(default_factory=list)
    prefill_avgs: list[float] = field(default_factory=list)
    decode_avgs: list[float] = field(default_factory=list)
    retracted_delta_sum: int = 0

    def finalize(self) -> dict[str, Any]:
        ownership = degrade_window_ownership(list(self.ownerships))
        out_per_gpu = (
            round(sum(self.output_per_gpu_rates) / len(self.output_per_gpu_rates), 4)
            if ownership == "exclusive" and self.output_per_gpu_rates
            else None
        )
        goodput_per_gpu = (
            round(sum(self.goodput_per_gpu_rates) / len(self.goodput_per_gpu_rates), 4)
            if ownership == "exclusive" and self.goodput_per_gpu_rates
            else None
        )
        def _ordered_whole_p95(
            delta_map: Mapping[float | str, float] | None, schema_changed: bool
        ) -> float | None:
            if schema_changed or not delta_map:
                return None
            finite_keys = sorted(k for k in delta_map if isinstance(k, (int, float)))
            ordered: list[tuple[float | str, float]] = [(k, delta_map[k]) for k in finite_keys]
            if "+Inf" in delta_map:
                ordered.append(("+Inf", delta_map["+Inf"]))
            return _quantile_from_cumulative_deltas_ms(ordered, quantile=0.95)

        whole_ttft_p95 = _ordered_whole_p95(self.ttft_delta_buckets, self.ttft_bucket_schema_changed)
        whole_tpot_p95 = _ordered_whole_p95(self.tpot_delta_buckets, self.tpot_bucket_schema_changed)
        return {
            "service_id": self.service_id,
            "service_name": self.service_name,
            "instance_id": self.instance_id,
            "node_id": self.node_id,
            "role": self.role or "unified",
            "model": self.model,
            "engine": self.engine,
            "card_count": self.card_count,
            "card_ownership": ownership,
            "window_start_ns": self.window_start_ns,
            "window_end_ns": self.window_end_ns,
            "prompt_tokens_total": self.prompt_tokens_total,
            "generation_tokens_total": self.generation_tokens_total,
            "cached_tokens_total": self.cached_tokens_total,
            "total_tokens_total": self.total_tokens_total,
            "input_tok_s_avg": _avg_opt(self.input_rates),
            "input_tok_s_peak": _max_opt(self.input_rates),
            "output_tok_s_avg": _avg_opt(self.output_rates),
            "output_tok_s_peak": _max_opt(self.output_rates),
            "output_tok_s_per_gpu_avg": out_per_gpu,
            "goodput_tok_s_per_gpu_avg": goodput_per_gpu,
            "spec_accept_rate": _avg_opt(self.spec_rates),
            "hbm_used_gib_peak": round(self.hbm_used_peak, 3) if self.hbm_used_peak is not None else None,
            "hbm_pct_avg": _avg_opt(self.hbm_pcts),
            "hbm_pct_peak": _max_opt(self.hbm_pcts),
            "kv_cache_pct_peak": round(self.kv_pct_peak, 2) if self.kv_pct_peak is not None else None,
            "ttft_p50_ms": _avg_opt(self.ttft_p50s),
            "ttft_p95_ms": _max_opt(self.ttft_p95s),
            "tpot_p95_ms": _max_opt(self.tpot_p95s),
            "engine_ttft_win_p95_ms": whole_ttft_p95 if whole_ttft_p95 is not None else _max_opt(self.eng_ttft_p95s),
            "engine_tpot_win_p95_ms": whole_tpot_p95 if whole_tpot_p95 is not None else _max_opt(self.eng_tpot_p95s),
            "engine_ttft_win_avg_ms": _avg_opt(self.eng_ttft_avgs),
            "engine_tpot_win_avg_ms": _avg_opt(self.eng_tpot_avgs),
            "engine_prefill_time_avg_ms": _avg_opt(self.prefill_avgs),
            "engine_decode_time_avg_ms": _avg_opt(self.decode_avgs),
            "retracted_delta": self.retracted_delta_sum,
        }


def _avg_opt(vals: Sequence[float]) -> float | None:
    return round(sum(vals) / len(vals), 4) if vals else None


def _max_opt(vals: Sequence[float]) -> float | None:
    return round(max(vals), 4) if vals else None


def _slice_cards(
    cards: Sequence[Mapping[str, Any]],
    device_indices: Sequence[int],
    raw_row: Mapping[str, Any],
) -> tuple[float | None, float | None, float | None, float | None, float | None, float | None, float | None, float | None]:
    """Slice cards_json by physical_device_indices; fallback to node aggregates when empty."""
    dev_set = {int(d) for d in device_indices if isinstance(d, int) or str(d).isdigit()}
    matched = [c for c in cards if int(c.get("card_index", -1)) in dev_set] if dev_set else []
    if not matched:
        return (
            raw_row.get("hbm_used_gib"),
            raw_row.get("hbm_total_gib"),
            raw_row.get("hbm_peak_pct"),
            raw_row.get("hbm_peak_pct"),
            raw_row.get("card_util_avg_pct"),
            raw_row.get("card_util_imbalance_pct"),
            raw_row.get("card_temp_max_c"),
            raw_row.get("card_power_total_w"),
        )
    useds = [float(c["hbm_used_gib"]) for c in matched if c.get("hbm_used_gib") is not None]
    totals = [float(c["hbm_total_gib"]) for c in matched if c.get("hbm_total_gib") is not None]
    pcts = [float(c["hbm_pct"]) for c in matched if c.get("hbm_pct") is not None]
    utils = [float(c["util_pct"]) for c in matched if c.get("util_pct") is not None]
    temps = [float(c["temp_c"]) for c in matched if c.get("temp_c") is not None]
    powers = [float(c["power_w"]) for c in matched if c.get("power_w") is not None]
    imb = round(max(utils) - min(utils), 2) if utils else None
    return (
        round(sum(useds), 3) if useds else None,
        round(sum(totals), 3) if totals else None,
        round(max(pcts), 2) if pcts else None,
        round(sum(pcts) / len(pcts), 2) if pcts else None,
        round(sum(utils) / len(utils), 2) if utils else None,
        imb,
        round(max(temps), 1) if temps else None,
        round(sum(powers), 1) if powers else None,
    )


def materialize_instance_metrics_stream(
    raw_rows: Iterator[Mapping[str, Any]],
    *,
    service_members: Sequence[Mapping[str, Any]],
    run_progress_by_run: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    run_target_instances: Mapping[str, Sequence[str]] | None = None,
    run_slo_limits: Mapping[str, Mapping[str, float]] | None = None,
    wide_gz_path: Path | None = None,
    summary_csv_path: Path | None = None,
    max_rate_gap_sec: float = 120.0,
) -> tuple[list[dict[str, Any]], int]:
    """Stream raw telemetry rows into wide JSONL.GZ (< 64 MiB heap) and return summary rows + wide count."""
    members_by_node: dict[str, list[dict[str, Any]]] = defaultdict(list)
    member_port_counts_by_node: dict[str, Counter[tuple[int, str]]] = defaultdict(Counter)
    for m in service_members:
        nid = str(m.get("node_id") or "").strip()
        if not nid:
            continue
        role = str(m.get("role") or "").strip() or "unified"
        devs = _safe_json(m.get("physical_device_indices") or m.get("physical_device_indices_json"), [])
        urls = _safe_json(m.get("metrics_urls") or m.get("metrics_urls_json"), [])
        clean_urls = [str(u) for u in urls if str(u).strip()]
        seen_member_ports: set[tuple[int, str]] = set()
        for u in clean_urls:
            ep = _parse_metrics_endpoint(u)
            if ep is not None and ep[1] is not None:
                seen_member_ports.add((ep[1], ep[2]))
        for pk in seen_member_ports:
            member_port_counts_by_node[nid][pk] += 1
        members_by_node[nid].append(
            {
                "service_id": str(m.get("service_id") or ""),
                "service_name": str(m.get("service_name") or m.get("display_name") or m.get("service_id") or ""),
                "instance_id": str(m.get("instance_id") or f"{nid}:{role}"),
                "node_id": nid,
                "role": role,
                "model": str(m.get("model") or ""),
                "engine": str(m.get("engine") or ""),
                "physical_device_indices": [int(x) for x in devs if isinstance(x, int) or str(x).isdigit()],
                "metrics_urls": clean_urls,
            }
        )

    states: dict[tuple[str, str, str, str], _InstanceState] = {}
    summaries: dict[tuple[str, str, str, str], _SummaryAccumulator] = {}
    progress_map = run_progress_by_run or {}
    targets_map = run_target_instances or {}
    slo_map = run_slo_limits or {}
    wide_count = 0

    gz_handle = gzip.open(wide_gz_path, mode="wt", encoding="utf-8", compresslevel=3) if wide_gz_path else None
    try:
        for raw in raw_rows:
            nid = str(raw.get("node_id") or "")
            ts_ns = int(raw.get("ts_ns") or 0)
            if not nid or ts_ns <= 0:
                continue
            cards = _safe_json(raw.get("cards") if "cards" in raw else raw.get("cards_json"), [])
            per_inst_list = _safe_json(
                raw.get("per_instance") if "per_instance" in raw else raw.get("per_instance_json"),
                [],
            )
            node_members = members_by_node.get(nid)
            if not node_members:
                node_members = [
                    {
                        "service_id": f"node:{nid}",
                        "service_name": nid,
                        "instance_id": f"node:{nid}",
                        "node_id": nid,
                        "role": "unified",
                        "model": "",
                        "engine": "",
                        "physical_device_indices": [],
                        "metrics_urls": [],
                    }
                ]

            run_id = str(raw.get("run_id") or "")
            prog = _nearest_progress(progress_map.get(run_id, ()), ts_ns) if run_id else None
            exp_id = str(prog.get("experiment_id") or "") if prog else ""
            stage_name = str(prog.get("stage_name") or "") if prog else ""
            node_port_counts = member_port_counts_by_node.get(nid)

            for idx, mem in enumerate(node_members):
                peer_devs = [
                    other["physical_device_indices"]
                    for j, other in enumerate(node_members)
                    if j != idx
                ]
                explicit_ownership = raw.get("_override_card_ownership")
                ownership = (
                    str(explicit_ownership)
                    if explicit_ownership in _OWNERSHIP_RANK
                    else classify_point_card_ownership(mem["physical_device_indices"], peer_devs)
                )
                devs = mem["physical_device_indices"]
                card_count = len(devs) if devs else (len(cards) if isinstance(cards, list) else 0)

                inst_snap = _match_per_instance(
                    per_inst_list,
                    mem["metrics_urls"],
                    instance_id=mem["instance_id"],
                    node_member_count=len(node_members),
                    member_port_counts=node_port_counts,
                )
                allow_node_engine_fallback = len(node_members) == 1
                src = inst_snap if inst_snap is not None else (raw if allow_node_engine_fallback else {})

                prompt_tot = _opt_int(
                    src.get("prompt_tokens_total", raw.get("engine_prompt_tokens_total") if allow_node_engine_fallback else None)
                )
                gen_tot = _opt_int(
                    src.get("generation_tokens_total", raw.get("engine_generation_tokens_total") if allow_node_engine_fallback else None)
                )
                cached_tot = _opt_int(
                    src.get("cached_tokens_total", raw.get("engine_cached_tokens_total") if allow_node_engine_fallback else None)
                )
                total_tot = (
                    (prompt_tot or 0) + (gen_tot or 0)
                    if (prompt_tot is not None or gen_tot is not None)
                    else None
                )
                draft_tot = _opt_int(src.get("spec_draft_tokens_total"))
                acc_tot = _opt_int(src.get("spec_accepted_tokens_total"))
                ttft_sum = _opt_float(
                    src.get("ttft_sum_s")
                    if src.get("ttft_sum_s") is not None
                    else (raw.get("engine_ttft_sum_s") if allow_node_engine_fallback else None)
                )
                ttft_cnt = _opt_int(
                    src.get("ttft_count")
                    if src.get("ttft_count") is not None
                    else (raw.get("engine_ttft_count") if allow_node_engine_fallback else None)
                )
                tpot_sum = _opt_float(
                    src.get("tpot_sum_s")
                    if src.get("tpot_sum_s") is not None
                    else (raw.get("engine_tpot_sum_s") if allow_node_engine_fallback else None)
                )
                tpot_cnt = _opt_int(
                    src.get("tpot_count")
                    if src.get("tpot_count") is not None
                    else (raw.get("engine_tpot_count") if allow_node_engine_fallback else None)
                )
                ttft_buckets = src.get("ttft_buckets") if isinstance(src.get("ttft_buckets"), Sequence) else None
                tpot_buckets = src.get("tpot_buckets") if isinstance(src.get("tpot_buckets"), Sequence) else None
                retracted_tot = _opt_int(
                    src.get("retracted_total", raw.get("engine_retracted_total") if allow_node_engine_fallback else None)
                )

                key = (mem["service_id"], mem["role"], mem["instance_id"], nid)
                st = states.setdefault(key, _InstanceState())
                dt_sec = (ts_ns - st.prev_ts_ns) / _NS_PER_SEC if st.prev_ts_ns is not None else None

                prompt_delta, input_tok_s = compute_counter_delta_and_rate(
                    st.prev_prompt, prompt_tot, dt_sec=dt_sec, max_rate_gap_sec=max_rate_gap_sec
                )
                gen_delta, output_tok_s = compute_counter_delta_and_rate(
                    st.prev_gen, gen_tot, dt_sec=dt_sec, max_rate_gap_sec=max_rate_gap_sec
                )
                cached_delta, _ = compute_counter_delta_and_rate(
                    st.prev_cached, cached_tot, dt_sec=dt_sec, max_rate_gap_sec=max_rate_gap_sec
                )
                total_tok_s = (
                    round((input_tok_s or 0.0) + (output_tok_s or 0.0), 4)
                    if (input_tok_s is not None or output_tok_s is not None)
                    else None
                )
                output_tok_s_per_gpu = (
                    round(output_tok_s / max(1, card_count), 4)
                    if (ownership == "exclusive" and output_tok_s is not None and card_count > 0)
                    else None
                )
                spec_rate = compute_spec_accept_rate(
                    st.prev_draft, draft_tot, st.prev_accepted, acc_tot,
                    dt_sec=dt_sec, max_rate_gap_sec=max_rate_gap_sec,
                )
                eng_ttft_ms = compute_window_latency_ms(
                    st.prev_ttft_sum, st.prev_ttft_cnt, ttft_sum, ttft_cnt,
                    dt_sec=dt_sec, max_rate_gap_sec=max_rate_gap_sec,
                )
                eng_tpot_ms = compute_window_latency_ms(
                    st.prev_tpot_sum, st.prev_tpot_cnt, tpot_sum, tpot_cnt,
                    dt_sec=dt_sec, max_rate_gap_sec=max_rate_gap_sec,
                )
                ttft_bucket_dt = (
                    (ts_ns - st.prev_ttft_buckets_ts_ns) / _NS_PER_SEC
                    if st.prev_ttft_buckets_ts_ns is not None
                    else None
                )
                tpot_bucket_dt = (
                    (ts_ns - st.prev_tpot_buckets_ts_ns) / _NS_PER_SEC
                    if st.prev_tpot_buckets_ts_ns is not None
                    else None
                )
                ttft_step_deltas: list[tuple[float | str, float]] | None = None
                ttft_step_status = "invalid"
                eng_ttft_p95_ms: float | None = None
                if (
                    st.prev_ttft_buckets is not None
                    and ttft_buckets is not None
                    and ttft_bucket_dt is not None
                    and ttft_bucket_dt > 0.0
                ):
                    ttft_step_deltas, ttft_step_status = _compute_bucket_step_deltas(
                        st.prev_ttft_buckets, ttft_buckets
                    )
                    if ttft_step_status == "ok" and ttft_step_deltas and ttft_bucket_dt <= max_rate_gap_sec:
                        eng_ttft_p95_ms = _quantile_from_cumulative_deltas_ms(ttft_step_deltas, quantile=0.95)
                tpot_step_deltas: list[tuple[float | str, float]] | None = None
                tpot_step_status = "invalid"
                eng_tpot_p95_ms: float | None = None
                if (
                    st.prev_tpot_buckets is not None
                    and tpot_buckets is not None
                    and tpot_bucket_dt is not None
                    and tpot_bucket_dt > 0.0
                ):
                    tpot_step_deltas, tpot_step_status = _compute_bucket_step_deltas(
                        st.prev_tpot_buckets, tpot_buckets
                    )
                    if tpot_step_status == "ok" and tpot_step_deltas and tpot_bucket_dt <= max_rate_gap_sec:
                        eng_tpot_p95_ms = _quantile_from_cumulative_deltas_ms(tpot_step_deltas, quantile=0.95)
                ret_delta = (
                    max(0, retracted_tot - st.prev_retracted)
                    if (retracted_tot is not None and st.prev_retracted is not None)
                    else 0
                )

                st.prev_ts_ns = ts_ns
                st.prev_prompt = prompt_tot
                st.prev_gen = gen_tot
                st.prev_cached = cached_tot
                st.prev_draft = draft_tot
                st.prev_accepted = acc_tot
                st.prev_ttft_sum = ttft_sum
                st.prev_ttft_cnt = ttft_cnt
                st.prev_tpot_sum = tpot_sum
                st.prev_tpot_cnt = tpot_cnt
                if ttft_buckets is not None:
                    st.prev_ttft_buckets = ttft_buckets
                    st.prev_ttft_buckets_ts_ns = ts_ns
                if tpot_buckets is not None:
                    st.prev_tpot_buckets = tpot_buckets
                    st.prev_tpot_buckets_ts_ns = ts_ns
                st.prev_retracted = retracted_tot

                goodput_tok_s: float | None = None
                goodput_per_gpu: float | None = None
                if prog and run_id:
                    run_targets = targets_map.get(run_id, ())
                    slo = slo_map.get(run_id)
                    if len(run_targets) == 1 and ownership == "exclusive" and slo:
                        win_tps = _opt_float(prog.get("win_tps"))
                        if win_tps is not None:
                            ttft_lim = slo.get("ttft_p95_ms")
                            tpot_lim = slo.get("tpot_p95_ms")
                            w_ttft = _opt_float(prog.get("win_ttft_p95_ms") or prog.get("ttft_p95_ms"))
                            w_tpot = _opt_float(prog.get("win_tpot_p95_ms") or prog.get("tpot_p95_ms"))
                            ok_ttft = ttft_lim is None or (w_ttft is not None and w_ttft <= ttft_lim)
                            ok_tpot = tpot_lim is None or (w_tpot is not None and w_tpot <= tpot_lim)
                            goodput_tok_s = round(win_tps, 4) if (ok_ttft and ok_tpot) else 0.0
                            goodput_per_gpu = round(goodput_tok_s / max(1, card_count), 4)

                (
                    hbm_used,
                    hbm_total,
                    hbm_peak,
                    hbm_avg,
                    util_avg,
                    util_imb,
                    temp_max,
                    power_w,
                ) = _slice_cards(cards, devs, raw)

                kv_pct = _opt_float(
                    src.get("kv_cache_usage_pct", raw.get("engine_kv_cache_usage_pct") if allow_node_engine_fallback else None)
                )
                prefill_ms = _opt_float(
                    src.get("prefill_time_avg_ms", raw.get("engine_prefill_time_avg_ms") if allow_node_engine_fallback else None)
                )
                decode_ms = _opt_float(
                    src.get("decode_time_avg_ms", raw.get("engine_decode_time_avg_ms") if allow_node_engine_fallback else None)
                )

                wide_row = {
                    "ts_ns": ts_ns,
                    "ts_iso": _ts_ns_to_iso(ts_ns),
                    "service_id": mem["service_id"],
                    "service_name": mem["service_name"],
                    "instance_id": mem["instance_id"],
                    "role": mem["role"],
                    "node_id": nid,
                    "physical_device_indices": devs,
                    "card_count": card_count,
                    "card_ownership": ownership,
                    "model": mem["model"],
                    "engine": mem["engine"],
                    "experiment_id": exp_id,
                    "run_id": run_id,
                    "stage_name": stage_name,
                    "prompt_tokens_total": prompt_tot,
                    "generation_tokens_total": gen_tot,
                    "cached_tokens_total": cached_tot,
                    "total_tokens_total": total_tot,
                    "prompt_tokens_delta": prompt_delta,
                    "generation_tokens_delta": gen_delta,
                    "cached_tokens_delta": cached_delta,
                    "input_tok_s": input_tok_s,
                    "output_tok_s": output_tok_s,
                    "total_tok_s": total_tok_s,
                    "output_tok_s_per_gpu": output_tok_s_per_gpu,
                    "goodput_tok_s": goodput_tok_s,
                    "goodput_tok_s_per_gpu": goodput_per_gpu,
                    "cum_rps": _opt_float(prog.get("cum_rps")) if prog else None,
                    "win_rps": _opt_float(prog.get("win_rps")) if prog else None,
                    "cum_tps": _opt_float(prog.get("cum_tps")) if prog else None,
                    "win_tps": _opt_float(prog.get("win_tps")) if prog else None,
                    "spec_draft_tokens_total": draft_tot,
                    "spec_accepted_tokens_total": acc_tot,
                    "spec_accept_rate": spec_rate,
                    "ttft_p50_ms": _opt_float(prog.get("ttft_p50_ms")) if prog else None,
                    "ttft_p95_ms": _opt_float(prog.get("ttft_p95_ms")) if prog else None,
                    "tpot_p95_ms": _opt_float(prog.get("tpot_p95_ms")) if prog else None,
                    "itl_p95_ms": _opt_float(prog.get("itl_p95_ms")) if prog else None,
                    "win_ttft_p95_ms": _opt_float(prog.get("win_ttft_p95_ms")) if prog else None,
                    "win_tpot_p95_ms": _opt_float(prog.get("win_tpot_p95_ms")) if prog else None,
                    "in_flight": _opt_int(prog.get("in_flight")) if prog else None,
                    "win_error_rate": _opt_float(prog.get("win_error_rate")) if prog else None,
                    "engine_ttft_win_p95_ms": eng_ttft_p95_ms,
                    "engine_tpot_win_p95_ms": eng_tpot_p95_ms,
                    "engine_ttft_win_avg_ms": eng_ttft_ms,
                    "engine_tpot_win_avg_ms": eng_tpot_ms,
                    "inst_hbm_used_gib": hbm_used,
                    "inst_hbm_total_gib": hbm_total,
                    "inst_hbm_peak_pct": hbm_peak,
                    "inst_hbm_avg_pct": hbm_avg,
                    "inst_card_util_avg_pct": util_avg,
                    "inst_card_util_imbalance_pct": util_imb,
                    "inst_card_temp_max_c": temp_max,
                    "inst_card_power_total_w": power_w,
                    "host_ram_pct": _opt_float(raw.get("host_ram_pct")),
                    "cpu_util_pct": _opt_float(raw.get("cpu_util_pct")),
                    "engine_kv_cache_usage_pct": kv_pct,
                    "engine_cache_hit_rate": _opt_float(
                        src.get("cache_hit_rate", raw.get("engine_cache_hit_rate") if allow_node_engine_fallback else None)
                    ),
                    "engine_queue_depth": _opt_int(
                        src.get("queue_depth", raw.get("engine_queue_depth") if allow_node_engine_fallback else None)
                    ),
                    "engine_running_requests": _opt_int(
                        src.get("running_requests", raw.get("engine_running_requests") if allow_node_engine_fallback else None)
                    ),
                    "engine_retracted_total": retracted_tot,
                    "engine_queue_time_avg_ms": _opt_float(
                        src.get("queue_time_avg_ms", raw.get("engine_queue_time_avg_ms") if allow_node_engine_fallback else None)
                    ),
                    "engine_prefill_time_avg_ms": prefill_ms,
                    "engine_decode_time_avg_ms": decode_ms,
                }
                if gz_handle is not None:
                    gz_handle.write(json.dumps(wide_row, ensure_ascii=False) + "\n")
                wide_count += 1

                acc = summaries.get(key)
                if acc is None:
                    acc = _SummaryAccumulator(
                        service_id=mem["service_id"],
                        service_name=mem["service_name"],
                        instance_id=mem["instance_id"],
                        node_id=nid,
                        role=mem["role"],
                        model=mem["model"],
                        engine=mem["engine"],
                        card_count=card_count,
                        window_start_ns=ts_ns,
                        window_end_ns=ts_ns,
                    )
                    summaries[key] = acc
                acc.window_start_ns = min(acc.window_start_ns, ts_ns)
                acc.window_end_ns = max(acc.window_end_ns, ts_ns)
                acc.ownerships.add(ownership)
                if prompt_tot is not None:
                    acc.prompt_tokens_total = prompt_tot
                if gen_tot is not None:
                    acc.generation_tokens_total = gen_tot
                if cached_tot is not None:
                    acc.cached_tokens_total = cached_tot
                if total_tot is not None:
                    acc.total_tokens_total = total_tot
                if input_tok_s is not None:
                    acc.input_rates.append(input_tok_s)
                if output_tok_s is not None:
                    acc.output_rates.append(output_tok_s)
                if output_tok_s_per_gpu is not None:
                    acc.output_per_gpu_rates.append(output_tok_s_per_gpu)
                if goodput_per_gpu is not None:
                    acc.goodput_per_gpu_rates.append(goodput_per_gpu)
                if spec_rate is not None:
                    acc.spec_rates.append(spec_rate)
                if hbm_used is not None:
                    acc.hbm_used_peak = max(acc.hbm_used_peak or hbm_used, hbm_used)
                if hbm_peak is not None:
                    acc.hbm_pcts.append(hbm_peak)
                if kv_pct is not None:
                    acc.kv_pct_peak = max(acc.kv_pct_peak or kv_pct, kv_pct)
                if wide_row["ttft_p50_ms"] is not None:
                    acc.ttft_p50s.append(wide_row["ttft_p50_ms"])
                if wide_row["ttft_p95_ms"] is not None:
                    acc.ttft_p95s.append(wide_row["ttft_p95_ms"])
                if wide_row["tpot_p95_ms"] is not None:
                    acc.tpot_p95s.append(wide_row["tpot_p95_ms"])
                if eng_ttft_p95_ms is not None:
                    acc.eng_ttft_p95s.append(eng_ttft_p95_ms)
                if eng_tpot_p95_ms is not None:
                    acc.eng_tpot_p95s.append(eng_tpot_p95_ms)
                if ttft_step_status == "schema_mismatch":
                    acc.ttft_bucket_schema_changed = True
                elif ttft_step_status == "ok" and ttft_step_deltas:
                    if acc.ttft_delta_buckets is None:
                        acc.ttft_delta_buckets = {b: d for b, d in ttft_step_deltas}
                    elif set(acc.ttft_delta_buckets) != {b for b, _ in ttft_step_deltas}:
                        acc.ttft_bucket_schema_changed = True
                    else:
                        for b, d in ttft_step_deltas:
                            acc.ttft_delta_buckets[b] += d
                if tpot_step_status == "schema_mismatch":
                    acc.tpot_bucket_schema_changed = True
                elif tpot_step_status == "ok" and tpot_step_deltas:
                    if acc.tpot_delta_buckets is None:
                        acc.tpot_delta_buckets = {b: d for b, d in tpot_step_deltas}
                    elif set(acc.tpot_delta_buckets) != {b for b, _ in tpot_step_deltas}:
                        acc.tpot_bucket_schema_changed = True
                    else:
                        for b, d in tpot_step_deltas:
                            acc.tpot_delta_buckets[b] += d
                if eng_ttft_ms is not None:
                    acc.eng_ttft_avgs.append(eng_ttft_ms)
                if eng_tpot_ms is not None:
                    acc.eng_tpot_avgs.append(eng_tpot_ms)
                if prefill_ms is not None:
                    acc.prefill_avgs.append(prefill_ms)
                if decode_ms is not None:
                    acc.decode_avgs.append(decode_ms)
                acc.retracted_delta_sum += ret_delta
    finally:
        if gz_handle is not None:
            gz_handle.close()

    summary_rows = [summaries[k].finalize() for k in sorted(summaries)]
    if summary_csv_path is not None:
        write_summary_csv(summary_csv_path, summary_rows)
    return summary_rows, wide_count
