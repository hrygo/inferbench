"""Three-state study comparability guard, checksums and environment fingerprints."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Iterable, Mapping

from inferbench.domain.study import (
    ArmRole,
    ComparabilityPolicy,
    Study,
    StudyBundle,
    StudySuiteSpec,
    WaiverCode,
)


class ComparabilityStatus(StrEnum):
    MATCH = "MATCH"
    MISMATCH = "MISMATCH"
    UNKNOWN_LEGACY = "UNKNOWN_LEGACY"


@dataclass(frozen=True)
class ComparabilityWarning:
    code: str
    message: str
    arm_id: str | None = None
    field: str = ""
    waived: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "arm_id": self.arm_id,
            "field": self.field,
            "waived": self.waived,
        }


@dataclass(frozen=True)
class ComparabilityResult:
    status: ComparabilityStatus
    warnings: tuple[ComparabilityWarning, ...] = ()
    legacy_inferred: bool = False

    @property
    def comparable(self) -> bool:
        return self.status != ComparabilityStatus.MISMATCH

    @property
    def blocking(self) -> bool:
        return self.status == ComparabilityStatus.MISMATCH

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "warnings": [w.to_dict() for w in self.warnings],
            "legacy_inferred": self.legacy_inferred,
            "comparable": self.comparable,
        }


def _canonical_sha(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compute_suite_checksum(spec: StudySuiteSpec | Mapping[str, Any]) -> str:
    if isinstance(spec, Mapping):
        spec = StudySuiteSpec.from_dict(spec)
    return spec.suite_checksum


def compute_hardware_class_fingerprint(fields: Mapping[str, Any]) -> str:
    return _canonical_sha(_normalise_fingerprint_fields(fields))


def _normalise_fingerprint_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    keys = (
        "vendor",
        "card_model",
        "card_count",
        "hbm_gib",
        "driver_version",
        "engine_image_digest",
        "weights_sha256",
        "tokenizer_checksum",
        "env_hash",
    )
    out: dict[str, Any] = {}
    for key in keys:
        val = fields.get(key)
        if val is None:
            alt = {
                "engine_image_digest": ("engine_image", "image_digest"),
                "weights_sha256": ("model_sha256", "weights_sha256"),
                "tokenizer_checksum": ("tokenizer_sha256",),
                "env_hash": ("runtime_env_fingerprint", "env_fingerprint"),
            }.get(key, ())
            for a in alt:
                if a in fields and fields[a] is not None:
                    val = fields[a]
                    break
        if val is not None:
            out[key] = str(val).lower() if key == "vendor" else val
    return out


def _extract_dict(summary: Mapping[str, Any]) -> dict[str, Any]:
    src = summary.get("summary") if isinstance(summary.get("summary"), Mapping) else summary
    merged = dict(src or {})
    for nested in ("extra", "fingerprint", "hardware", "environment", "run_summary"):
        if isinstance(merged.get(nested), Mapping):
            for k, v in merged[nested].items():
                merged.setdefault(k, v)
    return merged


def _extract_suite_spec(summary: Mapping[str, Any]) -> StudySuiteSpec | None:
    spec = _extract_dict(summary).get("suite_spec")
    if not isinstance(spec, Mapping):
        return None
    try:
        return StudySuiteSpec.from_dict(spec)
    except (TypeError, ValueError):
        return None


def extract_suite_checksum(summary: Mapping[str, Any]) -> str | None:
    s = _extract_dict(summary)
    direct = s.get("suite_checksum")
    if direct:
        return str(direct)
    spec = s.get("suite_spec")
    if isinstance(spec, Mapping):
        try:
            return compute_suite_checksum(spec)
        except Exception:
            return None
    return None


def extract_hardware_class_fingerprint(summary: Mapping[str, Any]) -> str | None:
    s = _extract_dict(summary)
    direct = s.get("hardware_class_fingerprint")
    if direct:
        return str(direct)
    fields = _normalise_fingerprint_fields(s)
    core = {"vendor", "card_model", "card_count", "hbm_gib"}
    return compute_hardware_class_fingerprint(fields) if len(fields) >= 3 and core & set(fields) else None


def extract_node_identity(summary: Mapping[str, Any]) -> str | None:
    s = _extract_dict(summary)
    direct = s.get("node_identity")
    if direct:
        return str(direct)
    node_id = s.get("node_id") or s.get("hostname") or s.get("host")
    if not node_id:
        return None
    return _canonical_sha({"node_id": str(node_id), "hostname": str(s.get("hostname") or node_id)})


COMPARABILITY_CALIBRATION_MISMATCH = "COMPARABILITY_CALIBRATION_MISMATCH"


def _extract_token_calibration_map(summary: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    top = _extract_dict(summary)
    by_stage = top.get("token_calibration_by_stage")
    out: dict[str, dict[str, Any]] = {}
    if isinstance(by_stage, Mapping) and by_stage:
        for k, v in by_stage.items():
            if isinstance(v, Mapping) and v:
                out[str(k)] = dict(v)
        if out:
            return out
    stages = top.get("stages")
    if isinstance(stages, Iterable) and not isinstance(stages, (str, bytes, Mapping)):
        for idx, st in enumerate(stages):
            if not isinstance(st, Mapping):
                continue
            metrics = st.get("metrics") if isinstance(st.get("metrics"), Mapping) else st
            st_extra = metrics.get("extra") if isinstance(metrics, Mapping) else None
            cal = st_extra.get("token_calibration") if isinstance(st_extra, Mapping) else None
            if isinstance(cal, Mapping) and cal:
                raw_name = st.get("stage_name")
                raw_seq = st.get("seq_no")
                base_key = (
                    str(raw_name)
                    if raw_name not in (None, "")
                    else (str(raw_seq) if raw_seq is not None and not isinstance(raw_seq, bool) else f"stage_{idx}")
                )
                stage_key = base_key if base_key not in out else f"{base_key}#{idx}"
                out[stage_key] = dict(cal)
        if out:
            return out
    raw = top.get("token_calibration")
    if isinstance(raw, Mapping) and raw:
        return {"_summary": dict(raw)}
    return {}


def _extract_token_calibration(summary: Mapping[str, Any]) -> dict[str, Any] | None:
    cal_map = _extract_token_calibration_map(summary)
    return next(iter(cal_map.values()), None)


def _parse_valid_cpt(eff: Mapping[str, Any]) -> float | None:
    src = str(eff.get("source") or "off").strip().lower()
    if "chars_per_token" not in eff or eff.get("chars_per_token") is None:
        return 4.0 if src == "off" else None
    raw_v = eff.get("chars_per_token")
    if isinstance(raw_v, bool):
        return None
    try:
        val = float(raw_v)
    except (TypeError, ValueError, OverflowError):
        return None
    return val if (math.isfinite(val) and val > 0.0) else None


def _compare_token_calibration(
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    arm_id: str | None,
) -> list[ComparabilityWarning]:
    b_map = _extract_token_calibration_map(baseline)
    c_map = _extract_token_calibration_map(candidate)
    if not b_map and not c_map:
        return []
    if list(b_map.keys()) == ["_summary"] and "_summary" not in c_map and c_map:
        pairs = [(sk, b_map["_summary"], c_cal) for sk, c_cal in c_map.items()]
    elif list(c_map.keys()) == ["_summary"] and "_summary" not in b_map and b_map:
        pairs = [(sk, b_cal, c_map["_summary"]) for sk, b_cal in b_map.items()]
    else:
        all_keys = list(dict.fromkeys([*b_map.keys(), *c_map.keys()]))
        pairs = [("" if sk == "_summary" else sk, b_map.get(sk), c_map.get(sk)) for sk in all_keys]
    out_warnings: list[ComparabilityWarning] = []
    for stage_lbl, b_cal, c_cal in pairs:
        if b_cal is None and c_cal is None:
            continue
        b_eff = b_cal or {"source": "off", "chars_per_token": 4.0}
        c_eff = c_cal or {"source": "off", "chars_per_token": 4.0}
        b_cpt = _parse_valid_cpt(b_eff)
        c_cpt = _parse_valid_cpt(c_eff)
        prefix = f"stage {stage_lbl} " if stage_lbl else ""
        if b_cpt is None or c_cpt is None:
            out_warnings.append(
                ComparabilityWarning(
                    COMPARABILITY_CALIBRATION_MISMATCH,
                    (
                        f"{prefix}invalid prompt token calibration value: "
                        f"baseline={b_eff.get('chars_per_token')!r}, candidate={c_eff.get('chars_per_token')!r}"
                    ),
                    arm_id,
                    "token_calibration",
                )
            )
            continue
        b_src = str(b_eff.get("source") or "off").strip().lower()
        c_src = str(c_eff.get("source") or "off").strip().lower()
        rel_drift = abs(b_cpt - c_cpt) / max(b_cpt, c_cpt, 1e-9)
        if b_src == c_src and rel_drift <= 0.05:
            continue
        out_warnings.append(
            ComparabilityWarning(
                COMPARABILITY_CALIBRATION_MISMATCH,
                (
                    f"{prefix}prompt token calibration mismatch: baseline ({b_src}, chars_per_token={b_cpt:g}) "
                    f"vs candidate ({c_src}, chars_per_token={c_cpt:g}, drift={rel_drift * 100.0:.1f}%)"
                ),
                arm_id,
                "token_calibration",
            )
        )
    return out_warnings


def infer_legacy_plan_checksum(summary: Mapping[str, Any], plan_checksum: str | None = None) -> str | None:
    if plan_checksum:
        return str(plan_checksum)
    s = _extract_dict(summary)
    return str(s["plan_checksum_sha256"]) if s.get("plan_checksum_sha256") else None


class ComparabilityGuard:
    def __init__(self, policy: ComparabilityPolicy | None = None) -> None:
        self.policy = policy or ComparabilityPolicy()

    @staticmethod
    def _codes(waivers: Iterable[Any] | None) -> set[str]:
        return {
            getattr(w, "waiver_code", w).value
            if hasattr(getattr(w, "waiver_code", w), "value")
            else str(getattr(w, "waiver_code", w))
            for w in (waivers or ())
        }

    def compare(
        self,
        baseline: Mapping[str, Any],
        candidate: Mapping[str, Any],
        *,
        baseline_plan_checksum: str | None = None,
        candidate_plan_checksum: str | None = None,
        arm_id: str | None = None,
        waivers: Iterable[Any] | None = None,
        require_same_node: bool = False,
        subset_checksum: str | None = None,
        baseline_suite_checksum: str | None = None,
        subset_atoms: Iterable[str] | None = None,
    ) -> ComparabilityResult:
        waived = self._codes(waivers)
        warnings: list[ComparabilityWarning] = []
        unknown = False
        base_spec = _extract_suite_spec(baseline)
        candidate_spec = _extract_suite_spec(candidate)
        base_actual = extract_suite_checksum(baseline)
        cand_suite = extract_suite_checksum(candidate)
        base_suite = base_actual
        if subset_checksum is not None:
            expected_subset = str(subset_checksum)
            atoms = [str(a) for a in subset_atoms] if subset_atoms is not None else (
                list(candidate_spec.atoms) if candidate_spec is not None else []
            )
            baseline_matches_declared = (
                baseline_suite_checksum is None or base_actual == str(baseline_suite_checksum)
            )
            if base_actual is None:
                base_suite = None
            elif not baseline_matches_declared:
                base_suite = base_actual
            elif base_spec is not None and atoms:
                base_suite = base_spec.subset_checksum(atoms)
            else:
                base_suite = expected_subset
        if base_suite is None or cand_suite is None:
            b_plan = infer_legacy_plan_checksum(baseline, baseline_plan_checksum)
            c_plan = infer_legacy_plan_checksum(candidate, candidate_plan_checksum)
            if b_plan and c_plan:
                base_suite, cand_suite = b_plan, c_plan
                unknown = True
            else:
                unknown = True
        anchor = str(baseline_suite_checksum) if baseline_suite_checksum else ""
        candidate_anchor = str(subset_checksum) if subset_checksum is not None else anchor
        anchor_mismatch = bool(anchor) and (
            (base_actual is not None and base_actual != anchor)
            or (cand_suite is not None and candidate_anchor and cand_suite != candidate_anchor)
        )
        if self.policy.require_same_suite_checksum and anchor_mismatch:
            waived_now = WaiverCode.COMPARABILITY_SUITE_MISMATCH.value in waived
            warnings.append(
                ComparabilityWarning(
                    WaiverCode.COMPARABILITY_SUITE_MISMATCH.value,
                    "suite checksum differs from the Study anchor",
                    arm_id,
                    "suite_checksum",
                    waived_now,
                )
            )
        elif self.policy.require_same_suite_checksum and base_suite and cand_suite and base_suite != cand_suite:
            waived_now = WaiverCode.COMPARABILITY_SUITE_MISMATCH.value in waived
            warnings.append(
                ComparabilityWarning(
                    WaiverCode.COMPARABILITY_SUITE_MISMATCH.value,
                    "suite checksum mismatch",
                    arm_id,
                    "suite_checksum",
                    waived_now,
                )
            )
        elif self.policy.require_same_suite_checksum and (not base_suite or not cand_suite):
            warnings.append(
                ComparabilityWarning(
                    "COMPARABILITY_UNKNOWN_LEGACY",
                    "suite checksum unavailable in legacy summary",
                    arm_id,
                    "suite_checksum",
                )
            )
            unknown = True
        base_hw = extract_hardware_class_fingerprint(baseline)
        cand_hw = extract_hardware_class_fingerprint(candidate)
        if self.policy.require_same_hardware_class_fingerprint and base_hw and cand_hw and base_hw != cand_hw:
            waived_now = WaiverCode.COMPARABILITY_ENV_MISMATCH.value in waived
            warnings.append(
                ComparabilityWarning(
                    WaiverCode.COMPARABILITY_ENV_MISMATCH.value,
                    "hardware class fingerprint mismatch",
                    arm_id,
                    "hardware_class_fingerprint",
                    waived_now,
                )
            )
        elif self.policy.require_same_hardware_class_fingerprint and (not base_hw or not cand_hw):
            warnings.append(
                ComparabilityWarning(
                    "COMPARABILITY_UNKNOWN_LEGACY",
                    "hardware class fingerprint unavailable",
                    arm_id,
                    "hardware_class_fingerprint",
                )
            )
            unknown = True
        if require_same_node:
            bn, cn = extract_node_identity(baseline), extract_node_identity(candidate)
            if bn and cn and bn != cn:
                waived_now = WaiverCode.COMPARABILITY_ENV_MISMATCH.value in waived
                warnings.append(
                    ComparabilityWarning(
                        WaiverCode.COMPARABILITY_ENV_MISMATCH.value,
                        "node identity mismatch for same-host comparison",
                        arm_id,
                        "node_identity",
                        waived_now,
                    )
                )
            elif not bn or not cn:
                warnings.append(
                    ComparabilityWarning(
                        "COMPARABILITY_UNKNOWN_LEGACY",
                        "node identity unavailable for same-host comparison",
                        arm_id,
                        "node_identity",
                    )
                )
                unknown = True
        if self.policy.forbid_mixed_semantic_scope:
            bs = str(_extract_dict(baseline).get("semantic_scope") or "")
            cs = str(_extract_dict(candidate).get("semantic_scope") or "")
            if not bs or not cs:
                warnings.append(ComparabilityWarning(
                    "COMPARABILITY_UNKNOWN_LEGACY", "semantic_scope unavailable in legacy summary",
                    arm_id, "semantic_scope",
                ))
                unknown = True
            elif bs != cs:
                waived_now = WaiverCode.GENERIC_SCOPE_OVERRIDE.value in waived
                warnings.append(
                    ComparabilityWarning(
                        WaiverCode.GENERIC_SCOPE_OVERRIDE.value,
                        "mixed semantic_scope",
                        arm_id,
                        "semantic_scope",
                        waived_now,
                    )
                )
        warnings.extend(_compare_token_calibration(baseline, candidate, arm_id=arm_id))
        from inferbench.adapters.analysis.scorecard_basis import inspect_summary_execution_validity

        cand_exec_warnings, _ = inspect_summary_execution_validity(
            candidate, arm_id=arm_id, waived_codes=waived
        )
        warnings.extend(cand_exec_warnings)
        blocking = [
            w
            for w in warnings
            if w.code
            in {
                WaiverCode.COMPARABILITY_SUITE_MISMATCH.value,
                WaiverCode.COMPARABILITY_ENV_MISMATCH.value,
                WaiverCode.GENERIC_SCOPE_OVERRIDE.value,
            }
            and not w.waived
        ]
        if blocking:
            return ComparabilityResult(ComparabilityStatus.MISMATCH, tuple(warnings), unknown)
        if unknown:
            return ComparabilityResult(ComparabilityStatus.UNKNOWN_LEGACY, tuple(warnings), True)
        return ComparabilityResult(ComparabilityStatus.MATCH, tuple(warnings), False)

    compare_pair = compare

    def evaluate(
        self,
        study: Study | StudyBundle,
        arm_summaries: Mapping[str, Any],
        *,
        baseline_ref: str | None = None,
        require_same_node: bool | None = None,
    ) -> list[ComparabilityWarning]:
        if not isinstance(study, StudyBundle):
            raise ValueError("ComparabilityGuard.evaluate requires a StudyBundle with arms/waivers")
        warnings, _ = self.evaluate_bundle(
            study, arm_summaries, baseline_ref=baseline_ref, require_same_node=require_same_node
        )
        return warnings

    def evaluate_bundle(
        self,
        bundle: StudyBundle,
        run_summaries: Mapping[str, Any],
        *,
        baseline_ref: str | None = None,
        require_same_node: bool | None = None,
    ) -> tuple[list[ComparabilityWarning], dict[str, ComparabilityResult]]:
        baseline = (
            bundle.find_arm(baseline_ref)
            if baseline_ref
            else next((a for a in bundle.arms if a.role == ArmRole.CONTROL), None)
        )
        if baseline is None:
            return [], {}
        base_seq = _as_summaries(run_summaries.get(baseline.arm_id) or run_summaries.get(baseline.label))
        if not base_seq:
            return [
                ComparabilityWarning("COMPARABILITY_UNKNOWN_LEGACY", "baseline run summary missing", baseline.arm_id)
            ], {
                arm.arm_id: ComparabilityResult(
                    ComparabilityStatus.UNKNOWN_LEGACY,
                    (
                        ComparabilityWarning(
                            "COMPARABILITY_UNKNOWN_LEGACY", "baseline run summary missing", arm.arm_id
                        ),
                    ),
                    True,
                )
                for arm in bundle.arms
                if arm.arm_id != baseline.arm_id
            }
        same_node = require_same_node
        if same_node is None:
            same_node = bundle.study.hardware_alignment.value == "same_host_serial"
        all_warnings: list[ComparabilityWarning] = []
        results: dict[str, ComparabilityResult] = {}
        for arm in bundle.arms:
            if arm.arm_id == baseline.arm_id:
                continue
            seq = _as_summaries(run_summaries.get(arm.arm_id) or run_summaries.get(arm.label))
            if not seq:
                warning = ComparabilityWarning(
                    "COMPARABILITY_RUN_MISSING", "arm run summary missing", arm.arm_id, "run_id"
                )
                all_warnings.append(warning)
                results[arm.arm_id] = ComparabilityResult(ComparabilityStatus.MISMATCH, (warning,))
                continue
            arm_waivers = [w for w in bundle.waivers if w.arm_id in (None, arm.arm_id)]
            subset = None
            if arm.role == ArmRole.QUALITY_ANCHOR and arm.lightweight_atoms:
                subset = bundle.study.suite_spec.subset_checksum(arm.lightweight_atoms)
            arm_warnings: list[ComparabilityWarning] = []
            statuses: list[ComparabilityStatus] = []
            for idx, candidate_summary in enumerate(seq):
                result = self.compare(
                    base_seq[idx % len(base_seq)],
                    candidate_summary,
                    arm_id=arm.arm_id,
                    waivers=arm_waivers,
                    require_same_node=bool(same_node),
                    subset_checksum=subset,
                    baseline_suite_checksum=bundle.study.suite_spec.suite_checksum,
                    subset_atoms=arm.lightweight_atoms,
                )
                arm_warnings.extend(result.warnings)
                statuses.append(result.status)
            status = (
                ComparabilityStatus.MISMATCH if ComparabilityStatus.MISMATCH in statuses
                else ComparabilityStatus.UNKNOWN_LEGACY if ComparabilityStatus.UNKNOWN_LEGACY in statuses
                else ComparabilityStatus.MATCH
            )
            results[arm.arm_id] = ComparabilityResult(
                status, tuple(arm_warnings), status == ComparabilityStatus.UNKNOWN_LEGACY
            )
            all_warnings.extend(arm_warnings)
        return all_warnings, results


def _as_summaries(value: Any) -> list[Mapping[str, Any]]:
    if not value:
        return []
    if isinstance(value, Mapping):
        return [value]
    return [v for v in value if isinstance(v, Mapping)]


def _first_summary(value: Any) -> Mapping[str, Any] | None:
    seq = _as_summaries(value)
    return seq[0] if seq else None
