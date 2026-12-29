"""Pure domain models, highlight window logic, credential stripping, and anonymization for fleet snapshots."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from inferbench.domain.policies import FORBIDDEN_TRACE_BODY_KEYS, redact_text

SENSITIVITY_MODES = frozenset({"internal_raw", "redacted"})
TELEMETRY_PRESETS = frozenset({"high_value", "long_term_summary", "full_window"})
CONFLICT_POLICIES = frozenset({"skip", "error", "allow_duplicate"})

_NS_PER_SEC = 1_000_000_000
MAX_FULL_WINDOW_RAW_DAYS = 7
DEFAULT_MAX_RAW_ROWS = 200_000

_WINDOW_SECONDS: dict[str, int] = {
    "1h": 3600,
    "6h": 6 * 3600,
    "24h": 24 * 3600,
    "1d": 24 * 3600,
    "7d": 7 * 86400,
    "14d": 14 * 86400,
    "30d": 30 * 86400,
    "90d": 90 * 86400,
}

_SECRET_KEY_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:api[_-]?key|authorization|bearer|password|passwd|pwd|secret|"
    r"credential|private[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"session[_-]?token|cluster[_-]?token|database[_-]?url|dsn|cookie|signing[_-]?key)(?:$|[^a-z0-9])"
)
_SECRET_FLAG_RE = re.compile(
    r"^--?(?:[a-z0-9_-]*[-_])?(?:api[-_]?key|token|secret|password|passwd|pwd|auth[-_]?token|"
    r"auth[-_]?key|cluster[-_]?token|private[-_]?key|dsn|cookie)$",
    re.IGNORECASE,
)
_BENIGN_TOKEN_KEYS = frozenset(
    {
        "maxtokens",
        "prompttokens",
        "completiontokens",
        "totaltokens",
        "inputtokens",
        "outputtokens",
        "avgtokens",
        "avgtokencount",
        "tokencount",
        "tokeneventszerocount",
        "tokenizers",
        "speculativenumdrafttokens",
        "engineprompttokenstotal",
        "enginecachedtokenstotal",
        "enginehicachehostusedtokens",
        "enginehicacheloadbacktokenstotal",
    }
)
_IPV4_RE = re.compile(r"(?<![A-Za-z0-9.])(\d{1,3}(?:\.\d{1,3}){3})(?![A-Za-z0-9.])")
_LOCAL_PATH_RE = re.compile(
    r"(?i)(?:file://|(?<![\w:</])(?:/(?:Users|home|root|var|tmp|private|opt|mnt)/|[A-Za-z]:\\)[^\s\"']+)"
)
_RFC5737_DOC_NETS = (
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
)


def parse_iso_to_ns(raw: str | None) -> int | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.astimezone(timezone.utc).timestamp() * _NS_PER_SEC)


def ns_to_iso(ts_ns: int | None) -> str:
    if not ts_ns or ts_ns <= 0:
        return ""
    return datetime.fromtimestamp(ts_ns / _NS_PER_SEC, tz=timezone.utc).isoformat(timespec="seconds")


def resolve_export_window_ns(
    *,
    window: str = "30d",
    since: str | None = None,
    until: str | None = None,
    now_ns: int | None = None,
) -> tuple[int, int]:
    end_ns = parse_iso_to_ns(until) if until else int(now_ns if now_ns is not None else datetime.now(timezone.utc).timestamp() * _NS_PER_SEC)
    if end_ns is None:
        raise ValueError(f"Invalid until timestamp: {until!r}")
    start_ns = parse_iso_to_ns(since) if since else None
    if start_ns is None:
        if since:
            raise ValueError(f"Invalid since timestamp: {since!r}")
        key = str(window or "30d").strip().lower()
        sec = _WINDOW_SECONDS.get(key)
        if sec is None:
            raise ValueError(f"Unsupported window {window!r}; expected one of: {', '.join(sorted(_WINDOW_SECONDS))}")
        start_ns = end_ns - sec * _NS_PER_SEC
    if end_ns <= start_ns:
        raise ValueError("Export time window requires until > since")
    return start_ns, end_ns


def _normalize_str_tuple(raw: Any) -> tuple[str, ...]:
    if not raw:
        return ()
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",")]
    elif isinstance(raw, Iterable):
        items = [str(x).strip() for x in raw]
    else:
        return ()
    return tuple(dict.fromkeys(x for x in items if x))


def _clamp_float(raw: Any, default: float, lo: float, hi: float) -> float:
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, val))


def _clamp_int(raw: Any, default: int, lo: int, hi: int) -> int:
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, val))


@dataclass(frozen=True)
class FleetHighlightThresholds:
    """Rules determining which 5s raw telemetry windows qualify as high-value."""

    hbm_peak_pct: float = 85.0
    kv_cache_pct: float = 80.0
    card_imbalance_pct: float = 25.0
    pad_sec: int = 300
    include_retracted: bool = True
    include_errors: bool = True
    include_queue_depth: bool = True
    include_events: bool = True
    include_linked_runs: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "hbm_peak_pct": self.hbm_peak_pct,
            "kv_cache_pct": self.kv_cache_pct,
            "card_imbalance_pct": self.card_imbalance_pct,
            "pad_sec": self.pad_sec,
            "include_retracted": self.include_retracted,
            "include_errors": self.include_errors,
            "include_queue_depth": self.include_queue_depth,
            "include_events": self.include_events,
            "include_linked_runs": self.include_linked_runs,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> FleetHighlightThresholds:
        d = raw if isinstance(raw, Mapping) else {}
        return cls(
            hbm_peak_pct=_clamp_float(d.get("hbm_peak_pct"), 85.0, 1.0, 100.0),
            kv_cache_pct=_clamp_float(d.get("kv_cache_pct"), 80.0, 1.0, 100.0),
            card_imbalance_pct=_clamp_float(d.get("card_imbalance_pct"), 25.0, 1.0, 100.0),
            pad_sec=_clamp_int(d.get("pad_sec"), 300, 0, 3600),
            include_retracted=bool(d.get("include_retracted", True)),
            include_errors=bool(d.get("include_errors", True)),
            include_queue_depth=bool(d.get("include_queue_depth", True)),
            include_events=bool(d.get("include_events", True)),
            include_linked_runs=bool(d.get("include_linked_runs", True)),
        )


@dataclass(frozen=True)
class FleetExportScope:
    """Validated user-defined scope for filtered fleet snapshot export."""

    source_cluster: str = "production"
    display_name: str = ""
    node_ids: tuple[str, ...] = ()
    vendors: tuple[str, ...] = ()
    include_offline_nodes: bool = False
    service_ids: tuple[str, ...] = ()
    models: tuple[str, ...] = ()
    include_stale_services: bool = False
    since: str | None = None
    until: str | None = None
    window: str = "30d"
    telemetry_preset: str = "high_value"
    focus_1m_days: int = 7
    max_raw_rows: int = DEFAULT_MAX_RAW_ROWS
    sensitivity_mode: str = "internal_raw"
    include_linked_experiments: bool = True
    embed_linked_experiments_bundle: bool = False
    thresholds: FleetHighlightThresholds = field(default_factory=FleetHighlightThresholds)

    def __post_init__(self) -> None:
        if self.telemetry_preset not in TELEMETRY_PRESETS:
            raise ValueError(
                f"Invalid telemetry_preset {self.telemetry_preset!r}; expected one of: {sorted(TELEMETRY_PRESETS)}"
            )
        if self.sensitivity_mode not in SENSITIVITY_MODES:
            raise ValueError(
                f"Invalid sensitivity_mode {self.sensitivity_mode!r}; expected one of: {sorted(SENSITIVITY_MODES)}"
            )
        if self.sensitivity_mode == "redacted" and self.embed_linked_experiments_bundle:
            raise ValueError(
                "embed_linked_experiments_bundle cannot be enabled with sensitivity_mode='redacted' "
                "because embedded experiment archives are not pseudonymized"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_cluster": self.source_cluster,
            "display_name": self.display_name,
            "node_ids": list(self.node_ids),
            "vendors": list(self.vendors),
            "include_offline_nodes": self.include_offline_nodes,
            "service_ids": list(self.service_ids),
            "models": list(self.models),
            "include_stale_services": self.include_stale_services,
            "since": self.since,
            "until": self.until,
            "window": self.window,
            "telemetry_preset": self.telemetry_preset,
            "focus_1m_days": self.focus_1m_days,
            "max_raw_rows": self.max_raw_rows,
            "sensitivity_mode": self.sensitivity_mode,
            "include_linked_experiments": self.include_linked_experiments,
            "embed_linked_experiments_bundle": self.embed_linked_experiments_bundle,
            "thresholds": self.thresholds.to_dict(),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> FleetExportScope:
        d = raw if isinstance(raw, Mapping) else {}
        preset = str(d.get("telemetry_preset") or "high_value").strip().lower()
        sens = str(d.get("sensitivity_mode") or "internal_raw").strip().lower()
        since_raw = str(d.get("since")).strip() if d.get("since") else None
        until_raw = str(d.get("until")).strip() if d.get("until") else None
        return cls(
            source_cluster=str(d.get("source_cluster") or "production").strip() or "production",
            display_name=str(d.get("display_name") or "").strip(),
            node_ids=_normalize_str_tuple(d.get("node_ids")),
            vendors=tuple(v.lower() for v in _normalize_str_tuple(d.get("vendors"))),
            include_offline_nodes=bool(d.get("include_offline_nodes", False)),
            service_ids=_normalize_str_tuple(d.get("service_ids")),
            models=_normalize_str_tuple(d.get("models")),
            include_stale_services=bool(d.get("include_stale_services", False)),
            since=since_raw,
            until=until_raw,
            window=str(d.get("window") or "30d").strip().lower(),
            telemetry_preset=preset,
            focus_1m_days=_clamp_int(d.get("focus_1m_days"), 7, 1, 90),
            max_raw_rows=_clamp_int(d.get("max_raw_rows"), DEFAULT_MAX_RAW_ROWS, 1000, 1_000_000),
            sensitivity_mode=sens,
            include_linked_experiments=bool(d.get("include_linked_experiments", True)),
            embed_linked_experiments_bundle=bool(d.get("embed_linked_experiments_bundle", False)),
            thresholds=FleetHighlightThresholds.from_dict(d.get("thresholds")),
        )


@dataclass(frozen=True)
class FleetSnapshotFileEntry:
    path: str
    size: int
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "size": self.size, "sha256": self.sha256}


@dataclass(frozen=True)
class FleetSnapshotManifest:
    schema_version: str
    export_id: str
    generated_at: str
    source_cluster: str
    display_name: str
    sensitivity_mode: str
    contains_real_ips: bool
    window_start_ns: int
    window_end_ns: int
    data_min_ts_ns: int
    data_max_ts_ns: int
    scope: dict[str, Any]
    filter_stats: dict[str, Any]
    counts: dict[str, int]
    files: tuple[FleetSnapshotFileEntry, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "export_id": self.export_id,
            "generated_at": self.generated_at,
            "source_cluster": self.source_cluster,
            "display_name": self.display_name,
            "sensitivity_mode": self.sensitivity_mode,
            "contains_real_ips": self.contains_real_ips,
            "window_start_ns": self.window_start_ns,
            "window_end_ns": self.window_end_ns,
            "data_min_ts_ns": self.data_min_ts_ns,
            "data_max_ts_ns": self.data_max_ts_ns,
            "scope": dict(self.scope),
            "filter_stats": dict(self.filter_stats),
            "counts": dict(self.counts),
            "files": [f.to_dict() for f in self.files],
        }


@dataclass(frozen=True)
class FleetExportPreview:
    source_cluster: str
    sensitivity_mode: str
    contains_real_ips: bool
    telemetry_preset: str
    window_start_ns: int
    window_end_ns: int
    counts: dict[str, int]
    filter_stats: dict[str, int]
    estimated_archive_bytes: int
    node_ids: tuple[str, ...] = ()
    service_ids: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_cluster": self.source_cluster,
            "sensitivity_mode": self.sensitivity_mode,
            "contains_real_ips": self.contains_real_ips,
            "telemetry_preset": self.telemetry_preset,
            "window_start_ns": self.window_start_ns,
            "window_end_ns": self.window_end_ns,
            "window_start": ns_to_iso(self.window_start_ns),
            "window_end": ns_to_iso(self.window_end_ns),
            "counts": dict(self.counts),
            "filter_stats": dict(self.filter_stats),
            "estimated_archive_bytes": self.estimated_archive_bytes,
            "node_ids": list(self.node_ids),
            "service_ids": list(self.service_ids),
            "warnings": list(self.warnings),
        }


def redact_cmdline(raw_cmdline: Any) -> list[str]:
    """Strip inline and space-separated credential flag values from command lines."""
    if not isinstance(raw_cmdline, (list, tuple)):
        return []
    out: list[str] = []
    redact_next = False
    for raw_tok in raw_cmdline:
        tok = str(raw_tok)
        if redact_next:
            out.append("[REDACTED]")
            redact_next = False
            continue
        if "=" in tok:
            flag, _, _val = tok.partition("=")
            if _SECRET_FLAG_RE.match(flag):
                out.append(f"{flag}=[REDACTED]")
                continue
        elif _SECRET_FLAG_RE.match(tok):
            out.append(tok)
            redact_next = True
            continue
        out.append(redact_text(tok))
    return out


def strip_credentials_from_value(value: Any, *, key_name: str = "") -> Any:
    """Always strip secrets/tokens/passwords/raw prompt bodies while preserving IPs/URLs/config."""
    if key_name:
        low = key_name.lower()
        if low in FORBIDDEN_TRACE_BODY_KEYS:
            return None
        norm = re.sub(r"[^a-z0-9]", "", low)
        if norm not in _BENIGN_TOKEN_KEYS and _SECRET_KEY_RE.search(key_name):
            return "[REDACTED]" if value not in (None, "", [], {}) else value
        if low in ("launch_cmdline", "cmdline") and isinstance(value, (list, tuple)):
            return redact_cmdline(value)
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if ks.lower() in FORBIDDEN_TRACE_BODY_KEYS:
                continue
            out[ks] = strip_credentials_from_value(v, key_name=ks)
        return out
    if isinstance(value, (list, tuple)):
        return [strip_credentials_from_value(item) for item in value]
    return value


class DeterministicAnonymizer:
    """Stable pseudonymizer for ``redacted`` mode preserving graph/IP referential integrity."""

    def __init__(self, *, node_ids: Sequence[str] = (), ips: Sequence[str] = ()) -> None:
        self._node_map: dict[str, str] = {}
        self._ip_map: dict[str, str] = {}
        self._next_ip_idx = 1
        for nid in sorted(set(str(x) for x in node_ids if x)):
            self.map_node_id(nid)
        for ip in sorted(set(str(x) for x in ips if x)):
            self.map_ip(ip)

    def map_node_id(self, node_id: str) -> str:
        raw = str(node_id or "").strip()
        if not raw:
            return raw
        if raw not in self._node_map:
            self._node_map[raw] = f"node-{len(self._node_map) + 1:02d}"
        return self._node_map[raw]

    def map_ip(self, raw_ip: str) -> str:
        text = str(raw_ip or "").strip()
        if not text:
            return text
        if text in self._ip_map:
            return self._ip_map[text]
        try:
            addr = ipaddress.IPv4Address(text)
        except ValueError:
            return text
        if addr.is_loopback or any(addr in net for net in _RFC5737_DOC_NETS):
            return text
        idx = self._next_ip_idx
        self._next_ip_idx += 1
        # Spread cleanly across 198.51.100.0/24 and 203.0.113.0/24
        if idx <= 250:
            mapped = f"198.51.100.{idx}"
        else:
            mapped = f"203.0.113.{((idx - 251) % 250) + 1}"
        self._ip_map[text] = mapped
        return mapped

    def redact_string(self, text: str) -> str:
        out = _IPV4_RE.sub(lambda m: self.map_ip(m.group(1)), text)
        out = _LOCAL_PATH_RE.sub("<redacted-path>", out)
        # Replace exact known node IDs longest-first to avoid partial corruption.
        for orig in sorted(self._node_map, key=len, reverse=True):
            if len(orig) >= 3 and orig in out:
                out = out.replace(orig, self._node_map[orig])
        return out

    def apply(self, value: Any, *, key_name: str = "") -> Any:
        if isinstance(value, str):
            low_key = key_name.lower()
            if low_key == "node_id":
                return self.map_node_id(value)
            if low_key in ("host_ip", "bind_host", "k8s_pod_ip"):
                return self.map_ip(value)
            if low_key == "hostname":
                return self._node_map.get(value, "host-redacted")
            return self.redact_string(value)
        if isinstance(value, Mapping):
            out: dict[str, Any] = {}
            for k, v in value.items():
                ks = str(k)
                new_k = self._node_map.get(ks, ks)
                out[new_k] = self.apply(v, key_name=ks)
            return out
        if isinstance(value, list):
            if key_name.lower() in ("node_ids", "target_nodes"):
                return [self.map_node_id(str(x)) for x in value]
            return [self.apply(item) for item in value]
        if isinstance(value, tuple):
            return [self.apply(item) for item in value]
        return value


def merge_highlight_windows(
    intervals: Iterable[tuple[int, int, str] | tuple[int, int, str, str]],
    *,
    min_ts_ns: int | None = None,
    max_ts_ns: int | None = None,
) -> list[dict[str, Any]]:
    """Merge overlapping [start_ns, end_ns, reason(, node_id)] intervals into clean sorted highlight windows."""
    normalized: list[tuple[int, int, str, str]] = []
    for item in intervals:
        start_ns, end_ns, reason = item[0], item[1], item[2]
        node_id = str(item[3]).strip() if len(item) >= 4 and item[3] is not None else ""
        s = int(start_ns)
        e = int(end_ns)
        if min_ts_ns is not None:
            s = max(s, int(min_ts_ns))
        if max_ts_ns is not None:
            e = min(e, int(max_ts_ns))
        if e < s:
            continue
        normalized.append((s, e, str(reason or "highlight"), node_id))
    if not normalized:
        return []
    normalized.sort(key=lambda x: (x[0], x[1]))
    merged: list[tuple[int, int, set[str], set[str], bool]] = []
    for s, e, reason, node_id in normalized:
        is_glob = not bool(node_id)
        if not merged or s > merged[-1][1]:
            nset = {node_id} if node_id else set()
            merged.append((s, e, {reason}, nset, is_glob))
        else:
            prev_s, prev_e, prev_r, prev_n, prev_glob = merged[-1]
            prev_r.add(reason)
            if node_id:
                prev_n.add(node_id)
            merged[-1] = (prev_s, max(prev_e, e), prev_r, prev_n, prev_glob or is_glob)
    return [
        {
            "window_id": f"hw_{idx:03d}",
            "start_ts_ns": s,
            "end_ts_ns": e,
            "start_at": ns_to_iso(s),
            "end_at": ns_to_iso(e),
            "duration_sec": round((e - s) / _NS_PER_SEC, 1),
            "reasons": sorted(reasons),
            "node_ids": [] if is_glob else sorted(node_ids),
        }
        for idx, (s, e, reasons, node_ids, is_glob) in enumerate(merged, start=1)
    ]


def is_empty_rollup_row(row: Mapping[str, Any]) -> bool:
    """Return True when a rollup row carries no samples or zero meaningful hardware/engine values."""
    sc = row.get("sample_count")
    if sc is not None and int(sc) <= 0:
        return True
    keys = (
        "hbm_peak_pct_avg",
        "hbm_peak_pct_max",
        "card_util_avg_pct_avg",
        "card_util_avg_pct_max",
        "host_ram_pct_avg",
        "cpu_util_pct_avg",
        "engine_kv_cache_usage_pct_avg",
        "engine_cache_hit_rate_avg",
        "engine_running_requests_avg",
        "engine_queue_depth_max",
    )
    if any(row.get(k) is not None for k in keys):
        return False
    if int(row.get("engine_retracted_delta") or 0) > 0:
        return False
    if int(row.get("error_samples") or 0) > 0:
        return False
    return True


def slice_cards_for_scope(
    cards: Sequence[Mapping[str, Any]],
    device_indices: Sequence[int] = (),
) -> tuple[float | None, float | None, list[dict[str, Any]]]:
    """Pure service-scoped HBM peak / util avg computation from raw card dicts."""
    scope_set = {int(i) for i in device_indices}
    audit_cards: list[dict[str, Any]] = []
    scoped_hbms: list[float] = []
    scoped_utils: list[float] = []
    for card in cards:
        if not isinstance(card, Mapping):
            continue
        raw_idx = card.get("card_index")
        idx = int(raw_idx) if raw_idx is not None else -1
        in_scope = (not scope_set) or (idx in scope_set)
        cd = dict(card)
        cd["in_service_scope"] = in_scope
        audit_cards.append(cd)
        if in_scope:
            if isinstance(card.get("hbm_pct"), (int, float)) and not isinstance(card.get("hbm_pct"), bool):
                scoped_hbms.append(float(card["hbm_pct"]))
            if isinstance(card.get("util_pct"), (int, float)) and not isinstance(card.get("util_pct"), bool):
                scoped_utils.append(float(card["util_pct"]))
    hbm_peak = round(max(scoped_hbms), 2) if scoped_hbms else None
    util_avg = round(sum(scoped_utils) / len(scoped_utils), 2) if scoped_utils else None
    return hbm_peak, util_avg, audit_cards


def _avg_nums(vals: Sequence[float]) -> float | None:
    return round(sum(vals) / len(vals), 3) if vals else None


def _weighted_avg_nums(pairs: Sequence[tuple[float, float]]) -> float | None:
    if not pairs:
        return None
    total_w = sum(w for _, w in pairs if w > 0)
    if total_w <= 0:
        return round(sum(v for v, _ in pairs) / len(pairs), 3)
    return round(sum(v * w for v, w in pairs if w > 0) / total_w, 3)


def aggregate_service_rollup_bucket(
    *,
    service_id: str,
    granularity: str,
    bucket_ts_ns: int,
    member_rows: Sequence[tuple[str, str, int, Mapping[str, Any]]],
    has_explicit_devices: bool,
    is_shared_node: bool = False,
) -> dict[str, Any]:
    """Aggregate member node rollup rows for one service and time bucket.

    Each tuple in ``member_rows`` is ``(node_id, role, allocated_card_count, rollup_row)``.
    Node-level telemetry is deduplicated by ``node_id`` so multi-member co-located
    instances on the same node never double-count samples, retracted counts, or averages.
    """
    hbm_avgs: list[tuple[float, float]] = []
    hbm_maxs: list[float] = []
    util_avgs: list[tuple[float, float]] = []
    util_maxs: list[float] = []
    kv_avgs: list[tuple[float, float]] = []
    kv_maxs: list[float] = []
    hit_avgs: list[tuple[float, float]] = []
    run_avgs: list[float] = []
    run_maxs: list[float] = []
    q_maxs: list[int] = []
    retracted_sum = 0
    error_sum = 0
    sample_sum = 0
    by_role: dict[str, dict[str, Mapping[str, Any]]] = {}
    unique_nodes: set[str] = set()
    allocated_cards = 0

    for node_id, role, cards, row in member_rows:
        allocated_cards += max(0, int(cards))
        r_key = str(role or "unified").strip().lower()
        by_role.setdefault(r_key, {})[node_id] = row
        if node_id in unique_nodes:
            continue
        unique_nodes.add(node_id)
        weight = float(max(1, int(row.get("sample_count") or 0)))
        sample_sum += int(row.get("sample_count") or 0)
        retracted_sum += int(row.get("engine_retracted_delta") or 0)
        error_sum += int(row.get("error_samples") or 0)
        for col, wbucket in (
            ("hbm_peak_pct_avg", hbm_avgs),
            ("card_util_avg_pct_avg", util_avgs),
            ("engine_kv_cache_usage_pct_avg", kv_avgs),
            ("engine_cache_hit_rate_avg", hit_avgs),
        ):
            val = row.get(col)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                wbucket.append((float(val), weight))
        for col, bucket in (
            ("hbm_peak_pct_max", hbm_maxs),
            ("card_util_avg_pct_max", util_maxs),
            ("engine_kv_cache_usage_pct_max", kv_maxs),
            ("engine_running_requests_avg", run_avgs),
            ("engine_running_requests_max", run_maxs),
        ):
            val = row.get(col)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                bucket.append(float(val))
        qv = row.get("engine_queue_depth_max")
        if isinstance(qv, (int, float)) and not isinstance(qv, bool):
            q_maxs.append(int(qv))

    role_breakdown: dict[str, dict[str, Any]] = {}
    for role_name, node_map in sorted(by_role.items()):
        rows = list(node_map.values())
        r_hbms = [float(r["hbm_peak_pct_max"]) for r in rows if isinstance(r.get("hbm_peak_pct_max"), (int, float))]
        r_utils = [
            (float(r["card_util_avg_pct_avg"]), float(max(1, int(r.get("sample_count") or 0))))
            for r in rows
            if isinstance(r.get("card_util_avg_pct_avg"), (int, float))
        ]
        r_kvs = [
            float(r["engine_kv_cache_usage_pct_max"])
            for r in rows
            if isinstance(r.get("engine_kv_cache_usage_pct_max"), (int, float))
        ]
        role_breakdown[role_name] = {
            "hbm_peak_pct_max": round(max(r_hbms), 2) if r_hbms else None,
            "card_util_avg_pct_avg": _weighted_avg_nums(r_utils),
            "engine_kv_cache_usage_pct_max": round(max(r_kvs), 2) if r_kvs else None,
            "engine_retracted_delta": sum(int(r.get("engine_retracted_delta") or 0) for r in rows),
        }

    # Historical node_telemetry_rollup is whole-node granularity (not per-card).
    if is_shared_node:
        basis = "node_level_proxy_shared"
    elif has_explicit_devices:
        basis = "node_level_proxy"
    else:
        basis = "whole_member_nodes"

    return {
        "service_id": service_id,
        "granularity": granularity,
        "bucket_ts_ns": int(bucket_ts_ns),
        "sample_count": sample_sum,
        "member_node_count": len(unique_nodes),
        "allocated_card_count": allocated_cards,
        "attribution_basis": basis,
        "hbm_peak_pct_avg": _weighted_avg_nums(hbm_avgs),
        "hbm_peak_pct_max": round(max(hbm_maxs), 2) if hbm_maxs else None,
        "card_util_avg_pct_avg": _weighted_avg_nums(util_avgs),
        "card_util_avg_pct_max": round(max(util_maxs), 2) if util_maxs else None,
        "engine_kv_cache_usage_pct_avg": _weighted_avg_nums(kv_avgs),
        "engine_kv_cache_usage_pct_max": round(max(kv_maxs), 2) if kv_maxs else None,
        "engine_cache_hit_rate_avg": _weighted_avg_nums(hit_avgs),
        "engine_running_requests_avg": round(sum(run_avgs), 3) if run_avgs else None,
        "engine_running_requests_max": round(sum(run_maxs), 2) if run_maxs else None,
        "engine_queue_depth_max": sum(q_maxs) if q_maxs else None,
        "engine_retracted_delta": retracted_sum,
        "error_samples": error_sum,
        "role_breakdown": role_breakdown,
    }


_TELEMETRY_NUMERIC_KEYS = frozenset(
    {
        "bucket_ts_ns",
        "ts_ns",
        "sample_count",
        "hbm_peak_pct_avg",
        "hbm_peak_pct_max",
        "hbm_peak_pct_min",
        "hbm_used_gib_avg",
        "hbm_used_gib_max",
        "hbm_used_gib",
        "hbm_total_gib",
        "hbm_peak_pct",
        "card_util_avg_pct_avg",
        "card_util_avg_pct_max",
        "card_util_avg_pct",
        "card_util_min_pct",
        "card_util_max_pct",
        "card_util_imbalance_pct_max",
        "card_util_imbalance_pct",
        "card_temp_max_c_max",
        "card_temp_max_c",
        "card_power_total_w_avg",
        "card_power_total_w_max",
        "card_power_total_w",
        "card_clock_avg_mhz",
        "hw_health_ok",
        "host_ram_used_gib",
        "host_ram_total_gib",
        "host_ram_pct_avg",
        "host_ram_pct_max",
        "host_ram_pct",
        "cpu_util_pct_avg",
        "cpu_util_pct_max",
        "cpu_util_pct",
        "net_err_total",
        "net_drop_total",
        "engine_kv_cache_usage_pct_avg",
        "engine_kv_cache_usage_pct_max",
        "engine_kv_cache_usage_pct",
        "engine_cache_hit_rate_avg",
        "engine_cache_hit_rate",
        "engine_queue_depth_max",
        "engine_queue_depth",
        "engine_running_requests_avg",
        "engine_running_requests_max",
        "engine_running_requests",
        "engine_retracted_delta",
        "engine_retracted_total",
        "engine_prompt_tokens_total",
        "engine_generation_tokens_total",
        "engine_cached_tokens_total",
        "engine_hicache_host_used_tokens",
        "engine_hicache_load_back_tokens_total",
        "engine_queue_time_avg_ms",
        "engine_prefill_time_avg_ms",
        "engine_decode_time_avg_ms",
        "engine_ttft_sum_s",
        "engine_ttft_count",
        "engine_tpot_sum_s",
        "engine_tpot_count",
        "error_samples",
        "member_node_count",
        "allocated_card_count",
        "seq_no",
    }
)
_TELEMETRY_ENUM_STR_KEYS = frozenset(
    {"granularity", "vendor", "source_mode", "collector_status", "attribution_basis"}
)
_KNOWN_SAFE_ENUM_VALUES = frozenset(
    {
        "1m",
        "15m",
        "raw",
        "hygon",
        "ascend",
        "nvidia",
        "cpu",
        "unknown",
        "idle",
        "experiment",
        "run",
        "active",
        "ok",
        "degraded",
        "error",
        "warn",
        "warning",
        "partial",
        "whole_member_nodes",
        "device_scoped_members",
        "node_level_proxy",
        "node_level_proxy_shared",
    }
)
_TELEMETRY_ID_STR_KEYS = frozenset({"service_id", "run_id", "stage_id"})
_TELEMETRY_CARD_NUMERIC_KEYS = frozenset(
    {
        "card_index",
        "hbm_used_gib",
        "hbm_total_gib",
        "hbm_pct",
        "util_pct",
        "temp_c",
        "power_w",
        "clock_mhz",
        "mem_used_mib",
        "mem_total_mib",
        "in_service_scope",
    }
)


def sanitize_telemetry_row(
    row: Mapping[str, Any],
    *,
    anonymizer: DeterministicAnonymizer | None = None,
) -> dict[str, Any]:
    """Security-equivalent fast path for telemetry rows avoiding regex on numeric columns."""
    out: dict[str, Any] = {}
    for k, v in row.items():
        if k in _TELEMETRY_NUMERIC_KEYS and (v is None or isinstance(v, (int, float, bool))):
            out[k] = v
            continue
        if k == "node_id" and isinstance(v, str):
            s = redact_text(v)
            out[k] = anonymizer.map_node_id(s) if anonymizer is not None else s
            continue
        if k in _TELEMETRY_ENUM_STR_KEYS and isinstance(v, str):
            if anonymizer is None and v in _KNOWN_SAFE_ENUM_VALUES:
                out[k] = v
            else:
                s = redact_text(v)
                out[k] = anonymizer.redact_string(s) if anonymizer is not None else s
            continue
        if k in _TELEMETRY_ID_STR_KEYS and isinstance(v, str):
            s = redact_text(v)
            out[k] = anonymizer.redact_string(s) if anonymizer is not None else s
            continue
        if k == "cards" and isinstance(v, list):
            clean_cards: list[Any] = []
            for card in v:
                if isinstance(card, Mapping):
                    c_out: dict[str, Any] = {}
                    for ck, cv in card.items():
                        cks = str(ck)
                        if cks in _TELEMETRY_CARD_NUMERIC_KEYS and (cv is None or isinstance(cv, (int, float, bool))):
                            c_out[cks] = cv
                        elif cks.lower() in FORBIDDEN_TRACE_BODY_KEYS:
                            continue
                        else:
                            val = strip_credentials_from_value(cv, key_name=cks)
                            if anonymizer is not None:
                                val = anonymizer.apply(val, key_name=cks)
                            c_out[cks] = val
                    clean_cards.append(c_out)
                else:
                    val = strip_credentials_from_value(card)
                    if anonymizer is not None:
                        val = anonymizer.apply(val)
                    clean_cards.append(val)
            out[k] = clean_cards
            continue
        if k == "role_breakdown" and isinstance(v, Mapping):
            clean_rb: dict[str, Any] = {}
            for role_name, role_val in v.items():
                rns = str(role_name)
                if isinstance(role_val, Mapping):
                    r_out: dict[str, Any] = {}
                    for rk, rv in role_val.items():
                        rks = str(rk)
                        if rks in _TELEMETRY_NUMERIC_KEYS and (rv is None or isinstance(rv, (int, float, bool))):
                            r_out[rks] = rv
                        elif rks.lower() in FORBIDDEN_TRACE_BODY_KEYS:
                            continue
                        else:
                            val = strip_credentials_from_value(rv, key_name=rks)
                            if anonymizer is not None:
                                val = anonymizer.apply(val, key_name=rks)
                            r_out[rks] = val
                    clean_rb[rns] = r_out
                else:
                    val = strip_credentials_from_value(role_val, key_name=rns)
                    if anonymizer is not None:
                        val = anonymizer.apply(val, key_name=rns)
                    clean_rb[rns] = val
            out[k] = clean_rb
            continue
        ks = str(k)
        if ks.lower() in FORBIDDEN_TRACE_BODY_KEYS:
            continue
        val = strip_credentials_from_value(v, key_name=ks)
        if anonymizer is not None:
            val = anonymizer.apply(val, key_name=ks)
            ks = anonymizer._node_map.get(ks, ks)
        out[ks] = val
    return out
