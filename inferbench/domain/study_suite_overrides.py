"""Pure-domain canonicalization and freezing helpers for StudySuiteSpec overrides (stdlib only, zero I/O)."""

from __future__ import annotations

import math
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

MAX_CUSTOM_STAGES_PER_ATOM = 32
_INT_STAGE_FIELDS = (
    ("concurrency", 1),
    ("num_requests", 1),
    ("prompt_tokens", 0),
    ("max_tokens", 0),
    ("estimated_duration_sec", 1),
)


def freeze_json_value(value: Any) -> Any:
    """Recursively freeze JSON-compatible containers into immutable Python structures."""
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): freeze_json_value(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))})
    if isinstance(value, (list, tuple)):
        return tuple(freeze_json_value(item) for item in value)
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"Non-finite float is not allowed: {value!r}")
    return value


def thaw_json_value(value: Any) -> Any:
    """Recursively convert frozen MappingProxyType/tuple containers back into plain JSON dicts/lists."""
    if isinstance(value, Mapping):
        return {str(k): thaw_json_value(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [thaw_json_value(item) for item in value]
    return value


def _check_finite_number(raw: Any, label: str, *, min_value: float = 0.0, max_value: float | None = None) -> float:
    if isinstance(raw, bool):
        raise ValueError(f"{label} must be a finite number, not bool")
    try:
        num = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label} must be a finite number, got {raw!r}") from exc
    if not math.isfinite(num):
        raise ValueError(f"{label} must be finite, got {raw!r}")
    if num < min_value:
        raise ValueError(f"{label} must be >= {min_value}, got {num}")
    if max_value is not None and num > max_value:
        raise ValueError(f"{label} must be <= {max_value}, got {num}")
    return num


def _check_int_field(raw: Any, label: str, min_value: int) -> int:
    num = _check_finite_number(raw, label, min_value=float(min_value))
    if not num.is_integer():
        raise ValueError(f"{label} must be an integer, got {raw!r}")
    return int(num)


def _canonicalize_override_mapping(ov: Mapping[str, Any], key: str) -> dict[str, Any]:
    int_bounds = dict(_INT_STAGE_FIELDS)
    out: dict[str, Any] = {}
    for raw_k, raw_v in sorted(ov.items(), key=lambda kv: str(kv[0])):
        fk = str(raw_k)
        if raw_v is None:
            continue
        if fk in int_bounds:
            out[fk] = _check_int_field(raw_v, f"atom_overrides.{key}.{fk}", int_bounds[fk])
        elif fk == "duration_sec":
            val = _check_finite_number(raw_v, f"atom_overrides.{key}.duration_sec", min_value=0.0)
            out[fk] = int(val) if val.is_integer() else round(val, 4)
        elif fk == "stages":
            if not isinstance(raw_v, (list, tuple)) or not raw_v:
                raise ValueError(f"atom_overrides.{key}.stages must be a non-empty list")
            if len(raw_v) > MAX_CUSTOM_STAGES_PER_ATOM:
                raise ValueError(
                    f"atom_overrides.{key}.stages exceeds maximum limit of {MAX_CUSTOM_STAGES_PER_ATOM}"
                )
            stages_out: list[dict[str, Any]] = []
            for idx, item in enumerate(raw_v):
                if not isinstance(item, Mapping):
                    raise ValueError(f"atom_overrides.{key}.stages[{idx}] must be an object")
                stage_obj: dict[str, Any] = {}
                for sk, sv in sorted(item.items(), key=lambda kv: str(kv[0])):
                    sf = str(sk)
                    if sv is None:
                        continue
                    if sf in int_bounds:
                        stage_obj[sf] = _check_int_field(sv, f"atom_overrides.{key}.stages[{idx}].{sf}", int_bounds[sf])
                    elif sf == "duration_sec":
                        val = _check_finite_number(sv, f"atom_overrides.{key}.stages[{idx}].duration_sec", min_value=0.0)
                        stage_obj[sf] = int(val) if val.is_integer() else round(val, 4)
                    else:
                        stage_obj[sf] = thaw_json_value(sv)
                stages_out.append(stage_obj)
            out[fk] = stages_out
        else:
            out[fk] = thaw_json_value(raw_v)
    return out


def canonicalize_atom_overrides(raw: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Validate and canonicalize ``StudySuiteSpec.atom_overrides`` into plain sorted dicts."""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("atom_overrides must be a mapping")
    out: dict[str, dict[str, Any]] = {}
    for raw_key, raw_ov in sorted(raw.items(), key=lambda kv: str(kv[0])):
        key = str(raw_key or "").strip()
        if not key:
            raise ValueError("atom_overrides keys must be non-empty strings")
        if not isinstance(raw_ov, Mapping):
            raise ValueError(f"atom_overrides.{key} must be a mapping")
        cleaned = _canonicalize_override_mapping(raw_ov, key)
        if cleaned:
            out[key] = cleaned
    return out


__all__ = [
    "MAX_CUSTOM_STAGES_PER_ATOM",
    "canonicalize_atom_overrides",
    "freeze_json_value",
    "thaw_json_value",
]
