"""Domain helpers separating static memory reservation from live usage.

Engines commonly pre-allocate a large fixed share of HBM/KV capacity at startup
(SGLang ``--mem-fraction-static`` / vLLM ``--gpu-memory-utilization``) and host
RAM pools may already be occupied before a benchmark stage begins.  Such an
occupied floor is *reserved* capacity, not live benchmark usage: judging raw
device/host occupancy percentages against absolute redlines falsely aborts and
fails healthy services.

This module attributes a measured occupancy to:

- ``floor_pct``: the larger of the pre-stage measured baseline and any declared
  static engine reservation;
- ``growth_pct``: raw percentage points of occupancy above that floor;
- ``live_pct``: growth expressed as a percentage of the *unreserved* headroom
  (``100 - floor_pct``), i.e. how much of the still-available capacity the live
  workload has consumed.

Without reservation context (floor 0) ``live_pct`` equals the measured value, so
legacy absolute-threshold semantics remain available as a fallback.  All
functions are pure and deterministic.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

_STATIC_RESERVATION_KEYS = frozenset({"mem_fraction_static", "gpu_memory_utilization"})
# Once measured growth exceeds a quarter of the unreserved headroom it is a
# substantial live allocation; raw absolute ceilings are then re-applied so a
# nearly full device (e.g. baseline 72% -> 97.5%) still aborts near OOM.  On a
# high floor allow bounded jitter (e.g. 97.0 -> 97.8), but never a flat 5pp
# tolerance that would exceed the remaining headroom and disable near-OOM checks.
_RAW_RECHECK_HEADROOM_FRACTION = 0.25
_RAW_RECHECK_JITTER_TOLERANCE_PP = 1.0
_RAW_RECHECK_JITTER_HEADROOM_FRACTION = 0.4
_MIN_GROWTH_TOLERANCE_PP = 0.05


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return num


def normalize_static_reserved_pct(value: Any) -> float | None:
    """Normalize an engine reservation fraction/percent into 0..100 percentage points.

    Convention: ``0 < value <= 1.0`` is treated as a decimal fraction (e.g. ``0.9`` -> ``90.0``),
    while ``1.0 < value <= 100.0`` is treated as percentage points.
    """
    num = _finite_float(value)
    if num is None or num <= 0.0 or num > 100.0:
        return None
    pct = num * 100.0 if num <= 1.0 else num
    return round(pct, 4)


def extract_static_reservation_pct(source: Mapping[str, Any] | None) -> float | None:
    """Extract the static HBM reservation percentage from engine flags/config mappings."""
    if not isinstance(source, Mapping):
        return None
    candidates: list[Mapping[str, Any]] = [source]
    for nested_key in ("key_flags", "flags", "runtime_config", "config", "extra_params"):
        nested = source.get(nested_key)
        if isinstance(nested, Mapping):
            candidates.append(nested)
    found: list[float] = []
    for mapping in candidates:
        for raw_key, raw_value in mapping.items():
            key = str(raw_key).strip().lstrip("-").replace("-", "_")
            if key not in _STATIC_RESERVATION_KEYS:
                continue
            pct = normalize_static_reserved_pct(raw_value)
            if pct is not None:
                found.append(pct)
    return max(found) if found else None


@dataclass(frozen=True)
class MemoryAttribution:
    """Measured occupancy split into reserved floor, raw growth and live headroom use."""

    measured_pct: float | None
    baseline_pct: float | None = None
    static_reserved_pct: float | None = None
    floor_pct: float = 0.0
    growth_pct: float | None = None
    live_pct: float | None = None
    pressure_pct: float | None = None

    @property
    def has_reservation_context(self) -> bool:
        return self.baseline_pct is not None or self.static_reserved_pct is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "measured_pct": self.measured_pct,
            "baseline_pct": self.baseline_pct,
            "static_reserved_pct": self.static_reserved_pct,
            "floor_pct": round(self.floor_pct, 4),
            "growth_pct": round(self.growth_pct, 4) if self.growth_pct is not None else None,
            "live_pct": round(self.live_pct, 4) if self.live_pct is not None else None,
            "pressure_pct": round(self.pressure_pct, 4) if self.pressure_pct is not None else None,
        }


def attribute_memory_pct(
    measured_pct: Any,
    *,
    baseline_pct: Any = None,
    static_reserved_pct: Any = None,
) -> MemoryAttribution:
    """Attribute measured occupancy against a reserved floor (baseline/static reservation)."""
    measured = _finite_float(measured_pct)
    baseline = _finite_float(baseline_pct)
    reserved = normalize_static_reserved_pct(static_reserved_pct)
    if baseline is not None:
        baseline = min(100.0, max(0.0, baseline))
    floor_parts = [v for v in (baseline, reserved) if v is not None]
    floor = min(100.0, max(floor_parts)) if floor_parts else 0.0
    if measured is None:
        return MemoryAttribution(
            measured_pct=None,
            baseline_pct=baseline,
            static_reserved_pct=reserved,
            floor_pct=floor,
        )
    measured = max(0.0, measured)
    growth = max(0.0, measured - floor)
    headroom = max(0.0, 100.0 - floor)
    if headroom <= 0.0:
        live = 100.0 if growth > 0.0 else 0.0
    else:
        live = round(growth / headroom * 100.0, 4)
    if not floor_parts:
        pressure = live
    else:
        jitter_tolerance = min(
            _RAW_RECHECK_JITTER_TOLERANCE_PP,
            headroom * _RAW_RECHECK_JITTER_HEADROOM_FRACTION,
        )
        raw_recheck_after = max(
            _MIN_GROWTH_TOLERANCE_PP,
            headroom * _RAW_RECHECK_HEADROOM_FRACTION,
            jitter_tolerance,
        )
        pressure = max(live, measured) if growth > raw_recheck_after else live
    return MemoryAttribution(
        measured_pct=measured,
        baseline_pct=baseline,
        static_reserved_pct=reserved,
        floor_pct=floor,
        growth_pct=round(growth, 4),
        live_pct=live,
        pressure_pct=round(pressure, 4),
    )


def describe_memory_attribution(label: str, attr: MemoryAttribution) -> str:
    """Human-readable audit detail separating reserved floor from live growth."""
    if not attr.has_reservation_context:
        return ""
    parts = [f"{label} static/baseline floor={attr.floor_pct:.1f}%"]
    if attr.baseline_pct is not None:
        parts.append(f"baseline={attr.baseline_pct:.1f}%")
    if attr.static_reserved_pct is not None:
        parts.append(f"static_reserved={attr.static_reserved_pct:.1f}%")
    if attr.growth_pct is not None:
        parts.append(f"growth_above_floor={attr.growth_pct:.1f}pp")
    if attr.live_pct is not None:
        parts.append(f"live_headroom_usage={attr.live_pct:.1f}%")
    if attr.pressure_pct is not None and attr.pressure_pct != attr.live_pct:
        parts.append(f"decision_pressure={attr.pressure_pct:.1f}%")
    return "; ".join(parts)
