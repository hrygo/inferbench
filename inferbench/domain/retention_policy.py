"""Pure domain policy, reference-protection sets, and GC report models for control-plane storage lifecycle."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

PREFLIGHT_ARCHIVE_SUFFIX = "_raw.tar.gz"
_PF_FILENAME_RE = re.compile(r"^(?P<prefix>.+)_pf_[0-9a-fA-F]{6,32}_raw\.tar\.gz$")
_TRAILING_HOST_RE = re.compile(
    r"^(?P<node>.+)_(?:(?:\d{1,3}\.){3}\d{1,3}|localhost)$"
)
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.-]+")

_TRUTHY_STRINGS = frozenset({"1", "true", "yes", "on"})
_FALSY_STRINGS = frozenset({"0", "false", "no", "off"})

COLD_STREAM_SUFFIX = ".jsonl.gz"


def sanitize_preflight_token(raw: str, *, fallback: str = "node") -> str:
    """Canonical filename token sanitizer shared by preflight collection, export, and GC."""
    return _SAFE_TOKEN_RE.sub("_", str(raw or "")).strip(".") or fallback


@dataclass(frozen=True)
class PreflightAttribution:
    """Resolved node attribution for one `*_raw.tar.gz` file in `artifacts/_preflight/`."""

    group_key: str
    matched_node_id: str | None
    is_pf_format: bool


def attribute_preflight_filename(
    filename: str,
    known_nodes: Sequence[tuple[str, str]] = (),
) -> PreflightAttribution | None:
    """Attribute a preflight archive filename to a registered `node_id` or fallback group key."""
    name = str(filename or "").strip()
    if not name or name.startswith(".") or not name.endswith(PREFLIGHT_ARCHIVE_SUFFIX):
        return None

    prepared: list[tuple[str, str, str]] = []
    for node_id, host_ip in known_nodes:
        nid = str(node_id or "").strip()
        if not nid:
            continue
        safe_node = sanitize_preflight_token(nid, fallback="node")
        safe_ip = sanitize_preflight_token(str(host_ip or ""), fallback="host")
        prepared.append((nid, safe_node, f"{safe_node}_{safe_ip}"))

    m = _PF_FILENAME_RE.match(name)
    if m is not None:
        prefix = m.group("prefix")
        for nid, _safe_node, pair_prefix in prepared:
            if prefix == pair_prefix:
                return PreflightAttribution(group_key=nid, matched_node_id=nid, is_pf_format=True)
        best_nid: str | None = None
        best_len = -1
        for nid, safe_node, _pair_prefix in prepared:
            cand_prefix = f"{safe_node}_"
            if prefix.startswith(cand_prefix) and len(safe_node) > best_len:
                remainder = prefix[len(cand_prefix) :]
                if remainder and ("_" not in remainder or remainder.replace(".", "").isdigit()):
                    best_nid = nid
                    best_len = len(safe_node)
        if best_nid is not None:
            return PreflightAttribution(group_key=best_nid, matched_node_id=best_nid, is_pf_format=True)
        host_match = _TRAILING_HOST_RE.match(prefix)
        group_key = host_match.group("node") if host_match is not None else prefix
        return PreflightAttribution(group_key=group_key or prefix, matched_node_id=None, is_pf_format=True)

    stem = name[: -len(PREFLIGHT_ARCHIVE_SUFFIX)]
    for nid, safe_node, pair_prefix in prepared:
        if stem in (nid, safe_node, pair_prefix):
            return PreflightAttribution(group_key=nid, matched_node_id=nid, is_pf_format=False)
    return PreflightAttribution(group_key=stem or name, matched_node_id=None, is_pf_format=False)


def _parse_bool_env(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = str(env.get(key, "") or "").strip().lower()
    if not raw:
        return default
    if raw in _TRUTHY_STRINGS:
        return True
    if raw in _FALSY_STRINGS:
        return False
    raise ValueError(f"{key} must be a boolean (true/false/1/0), got {env.get(key)!r}")


def _parse_non_neg_int_env(env: Mapping[str, str], key: str, default: int) -> int:
    raw = str(env.get(key, "") or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError as exc:
        raise ValueError(f"{key} must be a non-negative integer, got {raw!r}") from exc
    if val < 0:
        raise ValueError(f"{key} must be >= 0, got {val}")
    return val


@dataclass(frozen=True)
class StorageRetentionPolicy:
    """Configurable TTL, count, and byte quota policy for control-plane local file artifacts."""

    enabled: bool = True

    # 1. artifacts/_preflight/*_raw.tar.gz
    preflight_keep_per_node: int = 3
    preflight_ttl_sec: int = 30 * 86400  # 30 days (0 disables TTL)
    preflight_max_bytes: int = 2 * 1024 * 1024 * 1024  # 2 GiB (0 disables quota)
    export_preflight_keep_per_node: int = 1

    # 2. exports/inferbench_mirror_*.tar.gz (+ control_exports sync)
    export_ttl_sec: int = 7 * 86400  # 7 days (0 disables TTL)
    export_max_count: int = 20  # 0 disables count cap
    export_max_bytes: int = 10 * 1024 * 1024 * 1024  # 10 GiB (0 disables quota)

    # 3. artifacts/<experiment_id>/<run_id>/*.jsonl.gz (cold raw streams only; ledger & .json preserved)
    artifact_cold_stream_ttl_sec: int = 30 * 86400  # 30 days (0 disables TTL)
    artifact_cold_stream_max_runs: int = 200  # 0 disables run-count cap
    artifact_max_bytes: int = 20 * 1024 * 1024 * 1024  # 20 GiB (0 disables byte quota)

    # 4. .staging/, _mirrors/.tmp-*, installers/, offline_snapshots/ & low-disk watermark
    staging_part_max_age_sec: int = 1800  # 30 min for stale .part / .tmp files
    offline_snapshot_max_count: int = 0  # 0 = unlimited; active batch is never evicted
    offline_snapshot_max_bytes: int = 0  # 0 = unlimited; active batch is never evicted
    installer_keep_per_arch: int = 2  # 0 = unlimited; active platform upgrade package is never evicted
    min_free_disk_bytes: int = 2 * 1024 * 1024 * 1024  # 2 GiB low-disk watermark

    def __post_init__(self) -> None:
        int_fields = (
            "preflight_keep_per_node",
            "preflight_ttl_sec",
            "preflight_max_bytes",
            "export_preflight_keep_per_node",
            "export_ttl_sec",
            "export_max_count",
            "export_max_bytes",
            "artifact_cold_stream_ttl_sec",
            "artifact_cold_stream_max_runs",
            "artifact_max_bytes",
            "staging_part_max_age_sec",
            "offline_snapshot_max_count",
            "offline_snapshot_max_bytes",
            "installer_keep_per_arch",
            "min_free_disk_bytes",
        )
        for fname in int_fields:
            val = getattr(self, fname)
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise ValueError(f"{fname} must be a non-negative integer, got {val!r}")
        if self.export_preflight_keep_per_node < 1:
            raise ValueError("export_preflight_keep_per_node must be >= 1")

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> StorageRetentionPolicy:
        """Parse retention policy from process environment mapping without domain-side I/O."""
        defaults = cls()
        return cls(
            enabled=_parse_bool_env(env, "INFERBENCH_STORAGE_GC_ENABLED", defaults.enabled),
            preflight_keep_per_node=_parse_non_neg_int_env(
                env, "INFERBENCH_PREFLIGHT_KEEP_PER_NODE", defaults.preflight_keep_per_node
            ),
            preflight_ttl_sec=_parse_non_neg_int_env(
                env, "INFERBENCH_PREFLIGHT_TTL_SEC", defaults.preflight_ttl_sec
            ),
            preflight_max_bytes=_parse_non_neg_int_env(
                env, "INFERBENCH_PREFLIGHT_MAX_BYTES", defaults.preflight_max_bytes
            ),
            export_preflight_keep_per_node=max(
                1,
                _parse_non_neg_int_env(
                    env,
                    "INFERBENCH_EXPORT_PREFLIGHT_KEEP_PER_NODE",
                    defaults.export_preflight_keep_per_node,
                ),
            ),
            export_ttl_sec=_parse_non_neg_int_env(
                env, "INFERBENCH_EXPORT_TTL_SEC", defaults.export_ttl_sec
            ),
            export_max_count=_parse_non_neg_int_env(
                env, "INFERBENCH_EXPORT_MAX_COUNT", defaults.export_max_count
            ),
            export_max_bytes=_parse_non_neg_int_env(
                env, "INFERBENCH_EXPORT_MAX_BYTES", defaults.export_max_bytes
            ),
            artifact_cold_stream_ttl_sec=_parse_non_neg_int_env(
                env,
                "INFERBENCH_ARTIFACT_COLD_STREAM_TTL_SEC",
                defaults.artifact_cold_stream_ttl_sec,
            ),
            artifact_cold_stream_max_runs=_parse_non_neg_int_env(
                env,
                "INFERBENCH_ARTIFACT_COLD_STREAM_MAX_RUNS",
                defaults.artifact_cold_stream_max_runs,
            ),
            artifact_max_bytes=_parse_non_neg_int_env(
                env, "INFERBENCH_ARTIFACT_MAX_BYTES", defaults.artifact_max_bytes
            ),
            staging_part_max_age_sec=_parse_non_neg_int_env(
                env, "INFERBENCH_STAGING_PART_MAX_AGE_SEC", defaults.staging_part_max_age_sec
            ),
            offline_snapshot_max_count=_parse_non_neg_int_env(
                env,
                "INFERBENCH_OFFLINE_SNAPSHOT_MAX_COUNT",
                defaults.offline_snapshot_max_count,
            ),
            offline_snapshot_max_bytes=_parse_non_neg_int_env(
                env,
                "INFERBENCH_OFFLINE_SNAPSHOT_MAX_BYTES",
                defaults.offline_snapshot_max_bytes,
            ),
            installer_keep_per_arch=_parse_non_neg_int_env(
                env, "INFERBENCH_INSTALLER_KEEP_PER_ARCH", defaults.installer_keep_per_arch
            ),
            min_free_disk_bytes=_parse_non_neg_int_env(
                env, "INFERBENCH_STORAGE_MIN_FREE_BYTES", defaults.min_free_disk_bytes
            ),
        )

    def with_overrides(self, **overrides: Any) -> StorageRetentionPolicy:
        filtered = {k: v for k, v in overrides.items() if v is not None}
        return replace(self, **filtered) if filtered else self

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "preflight_keep_per_node": self.preflight_keep_per_node,
            "preflight_ttl_sec": self.preflight_ttl_sec,
            "preflight_max_bytes": self.preflight_max_bytes,
            "export_preflight_keep_per_node": self.export_preflight_keep_per_node,
            "export_ttl_sec": self.export_ttl_sec,
            "export_max_count": self.export_max_count,
            "export_max_bytes": self.export_max_bytes,
            "artifact_cold_stream_ttl_sec": self.artifact_cold_stream_ttl_sec,
            "artifact_cold_stream_max_runs": self.artifact_cold_stream_max_runs,
            "artifact_max_bytes": self.artifact_max_bytes,
            "staging_part_max_age_sec": self.staging_part_max_age_sec,
            "offline_snapshot_max_count": self.offline_snapshot_max_count,
            "offline_snapshot_max_bytes": self.offline_snapshot_max_bytes,
            "installer_keep_per_arch": self.installer_keep_per_arch,
            "min_free_disk_bytes": self.min_free_disk_bytes,
        }


@dataclass(frozen=True)
class ProtectedRunSet:
    """Four-way reference-integrity guard set preventing premature cold-stream slimming."""

    non_terminal_run_ids: frozenset[str] = frozenset()
    active_lease_run_ids: frozenset[str] = frozenset()
    unarchived_study_run_ids: frozenset[str] = frozenset()
    active_export_run_ids: frozenset[str] = frozenset()
    protect_all_runs_for_export: bool = False
    excluded_export_experiment_ids: frozenset[str] = frozenset()

    @property
    def all_explicit_run_ids(self) -> frozenset[str]:
        return (
            self.non_terminal_run_ids
            | self.active_lease_run_ids
            | self.unarchived_study_run_ids
            | self.active_export_run_ids
        )

    def reasons_for(self, run_id: str, experiment_id: str = "") -> tuple[str, ...]:
        reasons: list[str] = []
        if run_id in self.non_terminal_run_ids:
            reasons.append("non_terminal")
        if run_id in self.active_lease_run_ids:
            reasons.append("active_lease")
        if run_id in self.unarchived_study_run_ids:
            reasons.append("unarchived_study")
        if run_id in self.active_export_run_ids or (
            self.protect_all_runs_for_export
            and experiment_id not in self.excluded_export_experiment_ids
        ):
            reasons.append("active_export")
        return tuple(reasons)

    def is_protected(self, run_id: str, experiment_id: str = "") -> bool:
        return bool(self.reasons_for(run_id, experiment_id))

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "non_terminal_runs": len(self.non_terminal_run_ids),
            "active_lease_runs": len(self.active_lease_run_ids),
            "unarchived_study_runs": len(self.unarchived_study_run_ids),
            "active_export_runs": len(self.active_export_run_ids),
            "protect_all_runs_for_export": self.protect_all_runs_for_export,
            "total_explicit_protected_runs": len(self.all_explicit_run_ids),
        }


@dataclass(frozen=True)
class StorageGCReport:
    """Structured outcome of one control-plane storage lifecycle GC pass (real or dry-run)."""

    executed_at: str
    dry_run: bool = False
    skipped_disabled: bool = False
    staging_files_reaped: int = 0
    staging_bytes_reclaimed: int = 0
    preflight_files_deleted: int = 0
    preflight_temp_files_deleted: int = 0
    preflight_bytes_reclaimed: int = 0
    preflight_skipped_active_export: bool = False
    exports_expired: int = 0
    exports_missing_healed: int = 0
    export_orphan_files_deleted: int = 0
    export_temp_files_deleted: int = 0
    exports_protected: int = 0
    export_bytes_reclaimed: int = 0
    artifact_runs_slimmed: int = 0
    artifact_cold_files_deleted: int = 0
    artifact_temp_files_deleted: int = 0
    artifact_runs_protected: int = 0
    artifact_bytes_reclaimed: int = 0
    installer_files_deleted: int = 0
    installer_bytes_reclaimed: int = 0
    offline_snapshots_evicted: int = 0
    offline_snapshot_bytes_reclaimed: int = 0
    free_disk_bytes: int | None = None
    low_disk_warning: bool = False
    protected_summary: dict[str, Any] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def total_reclaimed_bytes(self) -> int:
        return (
            int(self.staging_bytes_reclaimed)
            + int(self.preflight_bytes_reclaimed)
            + int(self.export_bytes_reclaimed)
            + int(self.artifact_bytes_reclaimed)
            + int(self.installer_bytes_reclaimed)
            + int(self.offline_snapshot_bytes_reclaimed)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "executed_at": self.executed_at,
            "dry_run": self.dry_run,
            "skipped_disabled": self.skipped_disabled,
            "total_reclaimed_bytes": self.total_reclaimed_bytes,
            "staging": {
                "files_reaped": self.staging_files_reaped,
                "bytes_reclaimed": self.staging_bytes_reclaimed,
            },
            "preflight": {
                "files_deleted": self.preflight_files_deleted,
                "temp_files_deleted": self.preflight_temp_files_deleted,
                "bytes_reclaimed": self.preflight_bytes_reclaimed,
                "skipped_active_export": self.preflight_skipped_active_export,
            },
            "exports": {
                "expired": self.exports_expired,
                "missing_healed": self.exports_missing_healed,
                "orphan_files_deleted": self.export_orphan_files_deleted,
                "temp_files_deleted": self.export_temp_files_deleted,
                "protected": self.exports_protected,
                "bytes_reclaimed": self.export_bytes_reclaimed,
            },
            "artifacts": {
                "runs_slimmed": self.artifact_runs_slimmed,
                "cold_files_deleted": self.artifact_cold_files_deleted,
                "temp_files_deleted": self.artifact_temp_files_deleted,
                "runs_protected": self.artifact_runs_protected,
                "bytes_reclaimed": self.artifact_bytes_reclaimed,
            },
            "installers": {
                "files_deleted": self.installer_files_deleted,
                "bytes_reclaimed": self.installer_bytes_reclaimed,
            },
            "offline_snapshots": {
                "evicted": self.offline_snapshots_evicted,
                "bytes_reclaimed": self.offline_snapshot_bytes_reclaimed,
            },
            "free_disk_bytes": self.free_disk_bytes,
            "low_disk_warning": self.low_disk_warning,
            "protected_summary": dict(self.protected_summary),
            "details": dict(self.details),
        }
