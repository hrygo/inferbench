"""Custom per-stage override validation and expansion for atomic experiments.

Allows callers (Web UI, Control API, CLI, Agent Skills) to customize the exact
stage count (1..32) and per-stage parameters of an atom via
``overrides[atom_id]["stages"]`` without broadcasting scalar overrides across
every stage.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from dataclasses import replace as _replace
from typing import Any, Mapping

from inferbench.domain.models import AtomSpec, AtomStageTemplate

MAX_CUSTOM_STAGES_PER_ATOM = 32

UTILITY_SINGLE_STAGE_ATOMS: frozenset[str] = frozenset(
    {"env_probe_and_liveness", "cache_cleanup"}
)

ALLOWED_CUSTOM_STAGE_ITEM_KEYS: frozenset[str] = frozenset(
    {
        "template_suffix",
        "stage_suffix",
        "stage_label",
        "concurrency",
        "num_requests",
        "prompt_tokens",
        "max_tokens",
        "duration_sec",
        "estimated_duration_sec",
        "extra_params",
        "model",
    }
)

_CONCURRENCY_STAGE_SUFFIX = re.compile(r"_c\d+$")
_SAFE_SUFFIX_RE = re.compile(r"[^a-zA-Z0-9_]+")


@dataclass(frozen=True)
class ExpandedCustomStage:
    """Resolved custom stage template alongside per-stage overrides that outrank atom defaults."""

    template: AtomStageTemplate
    stage_extra: dict[str, Any]
    model: str | None = None
    template_suffix: str = ""


def parse_positive_int_steps(raw: Any) -> list[int] | None:
    """Parse a non-empty sequence of unique positive integers."""
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    out: list[int] = []
    seen: set[int] = set()
    for item in raw:
        if isinstance(item, bool):
            return None
        try:
            val = int(item)
        except (TypeError, ValueError):
            return None
        if val <= 0:
            return None
        if val not in seen:
            seen.add(val)
            out.append(val)
    return out


def scaled_step_requests(tmpl: AtomStageTemplate, c: int) -> int:
    """Compute a sensible default request count for a given concurrency step."""
    if c == 1 and tmpl.concurrency > 1:
        turns = int((tmpl.extra_params or {}).get("turns_per_user", 0) or 0)
        target = max(4, turns * 2) if turns > 0 else 4
        return max(tmpl.min_requests, min(tmpl.num_requests, target))
    return max(tmpl.num_requests, c * 2)


def _coerce_int(raw: Any, *, field: str, min_value: int, ov_key: str, idx: int) -> int:
    if isinstance(raw, bool):
        raise ValueError(f"{ov_key}.stages[{idx}].{field} must be an integer, got bool")
    if isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            raise ValueError(f"{ov_key}.stages[{idx}].{field} must be an integer, got {raw!r}")
        val = int(raw)
    elif isinstance(raw, int):
        val = raw
    else:
        try:
            val = int(raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{ov_key}.stages[{idx}].{field} must be an integer, got {raw!r}") from exc
    if val < min_value:
        raise ValueError(
            f"{ov_key}.stages[{idx}].{field} must be >= {min_value}, got {val}"
        )
    return val


def _coerce_shared_prefix_ratio(raw: Any, *, ov_key: str, idx: int) -> float:
    if isinstance(raw, bool):
        raise ValueError(
            f"{ov_key}.stages[{idx}].extra_params.shared_prefix_ratio must be a finite number, got bool"
        )
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            f"{ov_key}.stages[{idx}].extra_params.shared_prefix_ratio must be a finite number, got {raw!r}"
        ) from exc
    if not math.isfinite(val):
        raise ValueError(
            f"{ov_key}.stages[{idx}].extra_params.shared_prefix_ratio must be finite, got {raw!r}"
        )
    return round(min(0.95, max(0.0, val)), 4)


def coerce_duration_sec(raw: Any, *, ov_key: str, idx: int | None = None) -> float:
    label = f"{ov_key}.stages[{idx}].duration_sec" if idx is not None else f"duration_sec for {ov_key!r}"
    if isinstance(raw, bool):
        raise ValueError(f"{label} must be a finite number >= 0, got bool")
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label} must be a finite number >= 0, got {raw!r}") from exc
    if not math.isfinite(val) or val < 0.0:
        raise ValueError(f"{label} must be a finite number >= 0, got {raw!r}")
    return round(val, 4)


_coerce_duration_sec = coerce_duration_sec


def validate_custom_stages_override(
    ov_key: str,
    raw_stages: Any,
    *,
    strict: bool,
    warnings_out: list[str],
) -> None:
    """Validate structure and bounds of ``overrides[atom_id]['stages']``."""
    if "." in ov_key:
        raise ValueError(
            f"'stages' override is only supported on top-level atom keys, got {ov_key!r}"
        )
    if not isinstance(raw_stages, (list, tuple)) or not raw_stages:
        raise ValueError(
            f"stages for {ov_key!r} must be a non-empty list of stage objects"
        )
    if len(raw_stages) > MAX_CUSTOM_STAGES_PER_ATOM:
        raise ValueError(
            f"stages for {ov_key!r} exceeds maximum limit of {MAX_CUSTOM_STAGES_PER_ATOM} "
            f"(got {len(raw_stages)})"
        )
    if ov_key in UTILITY_SINGLE_STAGE_ATOMS and len(raw_stages) > 1:
        raise ValueError(
            f"Utility atom {ov_key!r} supports at most 1 stage (got {len(raw_stages)})"
        )
    for idx, item in enumerate(raw_stages):
        if not isinstance(item, Mapping):
            raise ValueError(f"{ov_key}.stages[{idx}] must be an object, got {type(item).__name__}")
        unknown = sorted(k for k in item if k not in ALLOWED_CUSTOM_STAGE_ITEM_KEYS)
        if unknown:
            msg = (
                f"Unknown fields in {ov_key}.stages[{idx}]: {', '.join(unknown)}; "
                f"supported={sorted(ALLOWED_CUSTOM_STAGE_ITEM_KEYS)}"
            )
            if strict:
                raise ValueError(msg)
            warnings_out.append(msg)
        if "concurrency" in item and item["concurrency"] is not None:
            _coerce_int(item["concurrency"], field="concurrency", min_value=1, ov_key=ov_key, idx=idx)
        if "num_requests" in item and item["num_requests"] is not None:
            _coerce_int(item["num_requests"], field="num_requests", min_value=1, ov_key=ov_key, idx=idx)
        if "prompt_tokens" in item and item["prompt_tokens"] is not None:
            _coerce_int(item["prompt_tokens"], field="prompt_tokens", min_value=0, ov_key=ov_key, idx=idx)
        if "max_tokens" in item and item["max_tokens"] is not None:
            _coerce_int(item["max_tokens"], field="max_tokens", min_value=0, ov_key=ov_key, idx=idx)
        if "duration_sec" in item and item["duration_sec"] is not None:
            _coerce_duration_sec(item["duration_sec"], ov_key=ov_key, idx=idx)
        if "estimated_duration_sec" in item and item["estimated_duration_sec"] is not None:
            _coerce_int(
                item["estimated_duration_sec"],
                field="estimated_duration_sec",
                min_value=1,
                ov_key=ov_key,
                idx=idx,
            )
        if "extra_params" in item and item["extra_params"] is not None:
            if not isinstance(item["extra_params"], Mapping):
                raise ValueError(f"{ov_key}.stages[{idx}].extra_params must be an object")
            if (
                "shared_prefix_ratio" in item["extra_params"]
                and item["extra_params"]["shared_prefix_ratio"] is not None
            ):
                _coerce_shared_prefix_ratio(
                    item["extra_params"]["shared_prefix_ratio"],
                    ov_key=ov_key,
                    idx=idx,
                )


def _sanitize_suffix(raw: str) -> str:
    cleaned = _SAFE_SUFFIX_RE.sub("_", raw.strip()).strip("_")
    return cleaned[:48]


def _derive_stage_suffix(
    atom: AtomSpec,
    base_tmpl: AtomStageTemplate,
    *,
    concurrency: int,
    prompt_tokens: int,
    extra: Mapping[str, Any],
    total_stages: int,
) -> str:
    if atom.atom_id == "context_length_ladder":
        lbl = f"{prompt_tokens // 1024}k" if prompt_tokens >= 1024 and prompt_tokens % 1024 == 0 else str(prompt_tokens)
        return f"ctx_{lbl}"
    if atom.atom_id == "prefix_ratio_matrix":
        ratio = float(extra.get("shared_prefix_ratio", base_tmpl.extra_params.get("shared_prefix_ratio", 0.0)))
        return f"prefix_r{int(round(ratio * 100))}"
    if _CONCURRENCY_STAGE_SUFFIX.search(base_tmpl.stage_suffix):
        prefix = base_tmpl.stage_suffix.rsplit("_c", 1)[0]
        return f"{prefix}_c{concurrency}"
    if total_stages > 1 and concurrency != base_tmpl.concurrency:
        return f"{base_tmpl.stage_suffix}_c{concurrency}"
    return base_tmpl.stage_suffix


def _derive_stage_label(
    atom: AtomSpec,
    base_tmpl: AtomStageTemplate,
    *,
    explicit_label: str,
    concurrency: int,
    prompt_tokens: int,
    extra: Mapping[str, Any],
    idx: int,
    total_stages: int,
) -> str:
    if explicit_label:
        return explicit_label
    if atom.atom_id == "context_length_ladder":
        lbl = f"{prompt_tokens // 1024}K" if prompt_tokens >= 1024 and prompt_tokens % 1024 == 0 else str(prompt_tokens)
        return f"{lbl} 上下文"
    if atom.atom_id == "prefix_ratio_matrix":
        ratio = float(extra.get("shared_prefix_ratio", base_tmpl.extra_params.get("shared_prefix_ratio", 0.0)))
        return f"共享 {int(round(ratio * 100))}%"
    if _CONCURRENCY_STAGE_SUFFIX.search(base_tmpl.stage_suffix):
        if concurrency == base_tmpl.concurrency and base_tmpl.stage_label:
            return base_tmpl.stage_label
        return "单路 (c=1)" if concurrency == 1 else f"并发 {concurrency}"
    if base_tmpl.stage_label:
        return base_tmpl.stage_label
    if total_stages > 1:
        return "单路 (c=1)" if concurrency == 1 else f"并发 {concurrency}"
    return ""


def expand_custom_stage_templates(
    atom: AtomSpec,
    raw_stages: Any,
) -> list[ExpandedCustomStage]:
    """Expand explicit ``overrides[atom_id]['stages']`` into unique stage templates."""
    base_templates = list(atom.stage_templates)
    if not base_templates:
        raise ValueError(f"Atom {atom.atom_id!r} has no stage_templates")
    by_suffix = {t.stage_suffix: t for t in base_templates}
    total = len(raw_stages)
    used_suffixes: set[str] = set()
    phase_counts: dict[str, int] = {}
    expanded: list[ExpandedCustomStage] = []

    for idx, raw_item in enumerate(raw_stages):
        item = dict(raw_item)
        tmpl_key = str(item.get("template_suffix") or "").strip()
        suffix_key = str(item.get("stage_suffix") or "").strip()
        if tmpl_key and tmpl_key in by_suffix:
            base_tmpl = by_suffix[tmpl_key]
        elif suffix_key and suffix_key in by_suffix:
            base_tmpl = by_suffix[suffix_key]
        elif total == len(base_templates) and idx < len(base_templates):
            base_tmpl = base_templates[idx]
        else:
            base_tmpl = base_templates[0]

        concurrency = (
            _coerce_int(item["concurrency"], field="concurrency", min_value=1, ov_key=atom.atom_id, idx=idx)
            if item.get("concurrency") is not None
            else base_tmpl.concurrency
        )
        num_requests = (
            _coerce_int(item["num_requests"], field="num_requests", min_value=1, ov_key=atom.atom_id, idx=idx)
            if item.get("num_requests") is not None
            else base_tmpl.num_requests
        )
        prompt_tokens = (
            _coerce_int(item["prompt_tokens"], field="prompt_tokens", min_value=0, ov_key=atom.atom_id, idx=idx)
            if item.get("prompt_tokens") is not None
            else base_tmpl.prompt_tokens
        )
        max_tokens = (
            _coerce_int(item["max_tokens"], field="max_tokens", min_value=0, ov_key=atom.atom_id, idx=idx)
            if item.get("max_tokens") is not None
            else base_tmpl.max_tokens
        )
        est_dur = (
            _coerce_int(
                item["estimated_duration_sec"],
                field="estimated_duration_sec",
                min_value=1,
                ov_key=atom.atom_id,
                idx=idx,
            )
            if item.get("estimated_duration_sec") is not None
            else base_tmpl.estimated_duration_sec
        )

        stage_extra = dict(item.get("extra_params") or {})
        if item.get("duration_sec") is not None:
            from inferbench.application.atom_catalog_validation import DURATION_INCOMPATIBLE_PROFILES

            dur_val = coerce_duration_sec(item["duration_sec"], ov_key=atom.atom_id, idx=idx)
            if (
                atom.atom_id not in UTILITY_SINGLE_STAGE_ATOMS
                and atom.atom_id != "slo_knee_point_finder"
            ):
                stage_extra["duration_sec"] = int(dur_val) if dur_val.is_integer() else dur_val
                if (
                    dur_val > 0
                    and item.get("estimated_duration_sec") is None
                    and base_tmpl.profile not in DURATION_INCOMPATIBLE_PROFILES
                ):
                    est_dur = max(est_dur, max(1, int(round(dur_val))))
        if "shared_prefix_ratio" in stage_extra and stage_extra["shared_prefix_ratio"] is not None:
            stage_extra["shared_prefix_ratio"] = _coerce_shared_prefix_ratio(
                stage_extra["shared_prefix_ratio"],
                ov_key=atom.atom_id,
                idx=idx,
            )

        merged_extra_preview = {**base_tmpl.extra_params, **stage_extra}
        if atom.atom_id == "prefix_cold_warm_pair":
            phase = str(merged_extra_preview.get("phase") or "").strip().lower()
            if phase:
                seen_phase = phase_counts.get(phase, 0)
                phase_counts[phase] = seen_phase + 1
                if seen_phase > 0 and "seed" not in stage_extra:
                    stage_extra["_step_seed_offset"] = seen_phase * 10007

        explicit_suffix = _sanitize_suffix(suffix_key) if suffix_key else ""
        base_suffix = explicit_suffix or _derive_stage_suffix(
            atom,
            base_tmpl,
            concurrency=concurrency,
            prompt_tokens=prompt_tokens,
            extra=merged_extra_preview,
            total_stages=total,
        )
        final_suffix = base_suffix
        if final_suffix in used_suffixes:
            dup_n = 2
            while f"{base_suffix}_{dup_n}" in used_suffixes:
                dup_n += 1
            final_suffix = f"{base_suffix}_{dup_n}"
        used_suffixes.add(final_suffix)

        explicit_label = str(item.get("stage_label") or "").strip()
        final_label = _derive_stage_label(
            atom,
            base_tmpl,
            explicit_label=explicit_label,
            concurrency=concurrency,
            prompt_tokens=prompt_tokens,
            extra=merged_extra_preview,
            idx=idx,
            total_stages=total,
        )

        resolved_tmpl = _replace(
            base_tmpl,
            stage_suffix=final_suffix,
            stage_label=final_label,
            concurrency=concurrency,
            num_requests=num_requests,
            prompt_tokens=prompt_tokens,
            max_tokens=max_tokens,
            estimated_duration_sec=est_dur,
            allow_concurrency_scaling=False,
        )
        item_model = str(item["model"]).strip() if item.get("model") else None
        expanded.append(
            ExpandedCustomStage(
                template=resolved_tmpl,
                stage_extra=stage_extra,
                model=item_model or None,
                template_suffix=base_tmpl.stage_suffix,
            )
        )

    return expanded


def expand_atom_stage_templates(
    atom: AtomSpec,
    atom_ov: dict[str, Any],
    *,
    concurrency_sweepable_atoms: frozenset[str],
    orthogonal_multi_template_atoms: frozenset[str],
    pure_concurrency_ladder_atoms: frozenset[str],
    single_stream_mode: bool = False,
    has_stage_overrides: bool = False,
) -> list[Any]:
    """Expand dynamic ladder/sweep grids when caller supplies grid overrides."""
    templates = list(atom.stage_templates)
    if not templates:
        return templates
    base = templates[0]
    if atom.atom_id == "context_length_ladder" and isinstance(atom_ov.get("context_lengths"), (list, tuple)):
        raw_lens = [max(256, int(v)) for v in atom_ov.pop("context_lengths") if int(v) > 0]
        if raw_lens:
            expanded = []
            for ptok in raw_lens:
                label = f"{ptok // 1024}k" if ptok >= 1024 and ptok % 1024 == 0 else str(ptok)
                conc = 1 if ptok >= 65536 else (2 if ptok >= 32768 else base.concurrency)
                expanded.append(
                    _replace(
                        base,
                        stage_suffix=f"ctx_{label}",
                        stage_label=f"{label.upper()} 上下文",
                        prompt_tokens=ptok,
                        concurrency=conc,
                    )
                )
            templates = expanded
    had_concurrency_steps = False
    if atom.atom_id in concurrency_sweepable_atoms and "concurrency_steps" in atom_ov:
        raw_steps = parse_positive_int_steps(atom_ov.pop("concurrency_steps"))
        if raw_steps:
            had_concurrency_steps = True
            atom_ov.pop("concurrency", None)
            if atom.atom_id in orthogonal_multi_template_atoms:
                if len(raw_steps) == 1:
                    c = raw_steps[0]
                    return [
                        _replace(
                            t,
                            concurrency=c,
                            num_requests=(
                                scaled_step_requests(t, c)
                                if "num_requests" not in atom_ov
                                else t.num_requests
                            ),
                            allow_concurrency_scaling=False,
                        )
                        for t in templates
                    ]
                out: list[Any] = []
                for step_idx, c in enumerate(raw_steps):
                    c_label = "单路 c=1" if c == 1 else f"并发 {c}"
                    for t in templates:
                        extra_p = dict(t.extra_params)
                        if atom.atom_id == "prefix_cold_warm_pair" and step_idx > 0:
                            extra_p["_step_seed_offset"] = step_idx * 10007
                        out.append(
                            _replace(
                                t,
                                stage_suffix=f"{t.stage_suffix}_c{c}",
                                stage_label=f"{t.stage_label or t.stage_suffix} · {c_label}",
                                concurrency=c,
                                num_requests=scaled_step_requests(t, c),
                                allow_concurrency_scaling=False,
                                extra_params=extra_p,
                            )
                        )
                return out
            base = templates[0]
            prefix = (
                base.stage_suffix.rsplit("_c", 1)[0]
                if _CONCURRENCY_STAGE_SUFFIX.search(base.stage_suffix)
                else base.stage_suffix
            )
            return [
                _replace(
                    base,
                    stage_suffix=f"{prefix}_c{c}",
                    stage_label="单路 (c=1)" if c == 1 else f"并发 {c}",
                    concurrency=c,
                    num_requests=scaled_step_requests(base, c),
                    allow_concurrency_scaling=False,
                )
                for c in raw_steps
            ]
    if atom.atom_id == "prefix_ratio_matrix" and isinstance(atom_ov.get("prefix_ratios"), (list, tuple)):
        raw_ratios = [min(0.95, max(0.0, float(v))) for v in atom_ov.pop("prefix_ratios")]
        if raw_ratios:
            return [
                _replace(
                    base,
                    stage_suffix=f"prefix_ratio_{int(round(r * 100))}",
                    stage_label=f"{int(round(r * 100))}% 前缀复用",
                    extra_params={**base.extra_params, "shared_prefix_ratio": r},
                )
                for r in raw_ratios
            ]
    if (
        single_stream_mode
        and not had_concurrency_steps
        and "concurrency" not in atom_ov
        and not has_stage_overrides
        and atom.atom_id in pure_concurrency_ladder_atoms
    ):
        base = templates[0]
        prefix = (
            base.stage_suffix.rsplit("_c", 1)[0]
            if _CONCURRENCY_STAGE_SUFFIX.search(base.stage_suffix)
            else base.stage_suffix
        )
        return [
            _replace(
                base,
                stage_suffix=f"{prefix}_c1",
                stage_label="单路 (c=1)",
                concurrency=1,
                num_requests=scaled_step_requests(base, 1),
                allow_concurrency_scaling=False,
            )
        ]
    return templates
