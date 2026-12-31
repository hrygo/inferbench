"""Shared collector assembly helpers (DRY) for Hygon, Ascend, and NVIDIA adapters."""

from __future__ import annotations

import platform
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from inferbench.adapters.collectors.engine_prom import aggregate_engine_metrics
from inferbench.adapters.collectors.host_psutil import collect_host_metrics
from inferbench.adapters.loadgen.external.toolchain import ExternalToolchain
from inferbench.domain.models import Arch, CardTelemetry, NodeCapabilities, TelemetrySample, Vendor
from inferbench.ports.runner import CommandResult, CommandRunnerPort


def classify_smi_failure(
    res: CommandResult,
    *,
    smi_name: str,
    driver: str,
    missing_msg_fn: Callable[[str], str],
) -> tuple[str, str] | None:
    """Classify a failed/timed-out vendor SMI execution into ``(status, error_message)``."""
    if res.timed_out:
        return "timeout", res.error or f"{smi_name} 采集超时"
    if (
        res.returncode == 127
        or "no such file" in (res.error or "").lower()
        or "not found" in (res.stderr or "").lower()
    ):
        return "error", missing_msg_fn(driver)
    if not res.ok:
        return "error", res.error or res.stderr.strip() or f"{smi_name} 退出码 {res.returncode}"
    return None


def detect_host_arch() -> Arch:
    """Detect runtime CPU architecture from ``platform.machine()``."""
    machine = platform.machine().strip().lower()
    if machine in ("aarch64", "arm64"):
        return Arch.AARCH64
    return Arch.X86_64


def build_node_capabilities(
    *,
    arch: Arch,
    vendor: Vendor,
    card_model: str,
    card_count: int,
    hbm_per_card_gib: float,
    driver_cli: str,
    runner: CommandRunnerPort,
    toolchain: ExternalToolchain,
) -> NodeCapabilities:
    """Assemble ``NodeCapabilities`` with shared host & external-runner probing."""
    host = collect_host_metrics()
    detected = toolchain.detect(runner)
    return NodeCapabilities(
        arch=arch,
        vendor=vendor,
        card_model=card_model,
        card_count=card_count,
        hbm_per_card_gib=hbm_per_card_gib,
        host_ram_gib=host.ram_total_gib or 0.0,
        cpu_cores=host.cpu_cores,
        driver_cli=driver_cli,
        external_runners=tuple(engine.value for engine, item in detected.items() if item.available),
        external_runner_versions={
            engine.value: item.version for engine, item in detected.items() if item.available
        },
        listening_ports=host.listening_ports,
    )


@dataclass(frozen=True)
class CardSummary:
    """Aggregated accelerator telemetry across all detected cards."""

    hbm_used_gib: float | None = None
    hbm_total_gib: float | None = None
    hbm_peak_pct: float | None = None
    util_avg: float | None = None
    util_min: float | None = None
    util_max: float | None = None
    util_imbalance: float | None = None
    temp_max_c: float | None = None
    power_total_w: float | None = None
    clock_avg_mhz: float | None = None


def summarize_cards(cards: Sequence[CardTelemetry]) -> CardSummary:
    """Compute cross-card aggregate metrics from normalized ``CardTelemetry`` rows."""
    if not cards:
        return CardSummary()
    useds = [c.hbm_used_gib for c in cards if c.hbm_used_gib is not None]
    totals = [c.hbm_total_gib for c in cards if c.hbm_total_gib is not None]
    pcts = [c.hbm_pct for c in cards if c.hbm_pct is not None]
    utils = [c.util_pct for c in cards if c.util_pct is not None]
    temps = [c.temp_c for c in cards if c.temp_c is not None]
    powers = [c.power_w for c in cards if c.power_w is not None]
    clocks = [c.clock_mhz for c in cards if c.clock_mhz is not None]

    util_min = round(min(utils), 2) if utils else None
    util_max = round(max(utils), 2) if utils else None
    util_imbalance = (
        round(util_max - util_min, 2) if util_max is not None and util_min is not None else None
    )
    return CardSummary(
        hbm_used_gib=round(sum(useds), 2) if useds else None,
        hbm_total_gib=round(sum(totals), 2) if totals else None,
        hbm_peak_pct=round(max(pcts), 2) if pcts else None,
        util_avg=round(sum(utils) / len(utils), 2) if utils else None,
        util_min=util_min,
        util_max=util_max,
        util_imbalance=util_imbalance,
        temp_max_c=round(max(temps), 1) if temps else None,
        power_total_w=round(sum(powers), 1) if powers else None,
        clock_avg_mhz=round(sum(clocks) / len(clocks), 1) if clocks else None,
    )


def _per_instance_identity_fields(meta: Mapping[str, Any] | None) -> dict[str, Any]:
    """Optional identity fields attached to one ``per_instance`` row."""
    if not isinstance(meta, Mapping):
        return {}
    instance_id = str(meta.get("instance_id") or "").strip()
    if not instance_id:
        return {}
    out: dict[str, Any] = {"instance_id": instance_id}
    for key in ("pod_ip", "container_port", "host_port", "node_port"):
        val = meta.get(key)
        if val is not None and val != "":
            out[key] = val
    alias_urls = meta.get("alias_urls")
    if isinstance(alias_urls, (list, tuple)):
        cleaned = [str(u) for u in alias_urls if str(u).strip()]
        if cleaned:
            out["alias_urls"] = cleaned
    return out


def build_telemetry_sample(
    *,
    node_id: str,
    vendor: Vendor,
    cards: tuple[CardTelemetry, ...],
    hw_health_ok: bool | None,
    status: str,
    error: str,
    metrics_urls: tuple[str, ...] = (),
    netns_pid_by_url: Mapping[str, int] | None = None,
    endpoint_identities: Mapping[str, Mapping[str, Any]] | None = None,
    summary: CardSummary | None = None,
    ts_ns: int | None = None,
) -> TelemetrySample:
    """Assemble a complete ``TelemetrySample`` with host & engine Prometheus metrics."""
    host = collect_host_metrics()
    em = aggregate_engine_metrics(
        metrics_urls,
        netns_pid_by_url=netns_pid_by_url,
        endpoint_identities=endpoint_identities,
    )
    agg = summary if summary is not None else summarize_cards(cards)
    ident_map = endpoint_identities or {}
    per_instance = tuple(
        {
            "metrics_url": url,
            **snap.to_dict(),
            **_per_instance_identity_fields(ident_map.get(url)),
        }
        for url, snap in (em.per_endpoint or {}).items()
    )
    return TelemetrySample(
        ts_ns=ts_ns if ts_ns is not None else time.time_ns(),
        node_id=node_id,
        vendor=vendor,
        hbm_used_gib=agg.hbm_used_gib,
        hbm_total_gib=agg.hbm_total_gib,
        hbm_peak_pct=agg.hbm_peak_pct,
        card_util_avg_pct=agg.util_avg,
        card_util_min_pct=agg.util_min,
        card_util_max_pct=agg.util_max,
        card_util_imbalance_pct=agg.util_imbalance,
        card_temp_max_c=agg.temp_max_c,
        card_power_total_w=agg.power_total_w,
        card_clock_avg_mhz=agg.clock_avg_mhz,
        hw_health_ok=hw_health_ok,
        host_ram_used_gib=host.ram_used_gib,
        host_ram_total_gib=host.ram_total_gib,
        host_ram_pct=host.ram_pct,
        cpu_util_pct=host.cpu_util_pct,
        net_err_total=host.net_err_total,
        net_drop_total=host.net_drop_total,
        engine_retracted_total=em.retracted_total,
        engine_cache_hit_rate=em.cache_hit_rate,
        engine_queue_depth=em.queue_depth,
        engine_running_requests=em.running_requests,
        engine_kv_cache_usage_pct=em.kv_cache_usage_pct,
        engine_prompt_tokens_total=em.prompt_tokens_total,
        engine_generation_tokens_total=em.generation_tokens_total,
        engine_cached_tokens_total=em.cached_tokens_total,
        engine_hicache_host_used_tokens=em.hicache_host_used_tokens,
        engine_hicache_load_back_tokens_total=em.hicache_load_back_tokens_total,
        engine_queue_time_avg_ms=em.queue_time_avg_ms,
        engine_prefill_time_avg_ms=em.prefill_time_avg_ms,
        engine_decode_time_avg_ms=em.decode_time_avg_ms,
        engine_ttft_sum_s=em.ttft_sum_s,
        engine_ttft_count=em.ttft_count,
        engine_tpot_sum_s=em.tpot_sum_s,
        engine_tpot_count=em.tpot_count,
        engine_spec_accept_length=em.spec_accept_length,
        engine_spec_accept_rate=em.spec_accept_rate,
        engine_kv_transfer_time_avg_ms=em.kv_transfer_time_avg_ms,
        collector_status=status,
        collector_error=error if status != "ok" else "",
        cards=cards,
        per_instance=per_instance,
    )
