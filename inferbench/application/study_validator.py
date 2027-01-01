"""Static study validation (OFAT, safe spawn AST, DAG, injectable engine rules)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from inferbench.domain.study import (
    ArmRole,
    RuleFinding,
    Study,
    StudyArm,
    StudyBundle,
    StudyTopologyMode,
    StudyTrack,
    StudyWave,
)
from inferbench.domain.wave_rules import validate_parent_refs, validate_spawn_rules

LINKED_PARAM_PAIRS: tuple[frozenset[str], ...] = (
    frozenset({"max_running_requests", "cuda_graph_max_bs"}),
    frozenset({"max_num_seqs", "decode_cudagraph_capture_request_sizes"}),
)


@dataclass
class ValidationResult:
    errors: list[RuleFinding] = field(default_factory=list)
    warnings: list[RuleFinding] = field(default_factory=list)

    @property
    def valid(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "errors": [e.to_dict() for e in self.errors],
            "warnings": [w.to_dict() for w in self.warnings],
        }


class StudyValidator:
    def __init__(
        self,
        engine_rules: Mapping[str, Any] | Sequence[Any] | None = None,
        *,
        linked_param_pairs: Sequence[frozenset[str]] = LINKED_PARAM_PAIRS,
    ) -> None:
        if isinstance(engine_rules, Mapping):
            self.engine_rules = dict(engine_rules)
        else:
            self.engine_rules = {str(getattr(r, "engine", "")): r for r in (engine_rules or [])}
        self.linked_param_pairs = tuple(linked_param_pairs)

    def validate(
        self,
        study: Study | StudyBundle,
        tracks: Sequence[StudyTrack] | None = None,
        waves: Sequence[StudyWave] | None = None,
        arms: Sequence[StudyArm] | None = None,
        *,
        strict: bool = False,
        known_service_ids: set[str] | frozenset[str] | None = None,
    ) -> ValidationResult:
        if isinstance(study, StudyBundle):
            bundle = study
            study, tracks, waves, arms = bundle.study, bundle.tracks, bundle.waves, bundle.arms
        tracks, waves, arms = list(tracks or []), list(waves or []), list(arms or [])
        out = ValidationResult()
        effective_strict = bool(strict) or any(str(a.service_id or "").strip() for a in arms)
        self._validate_topology(study, tracks, waves, arms, out)
        self._validate_suite_and_services(study, arms, out, strict=effective_strict, known_service_ids=known_service_ids)
        self._validate_rules_and_dag(tracks, waves, arms, out)
        self._validate_ofat(study, tracks, arms, out)
        self._validate_engine(arms, out)
        return out

    validate_study = validate

    @staticmethod
    def _err(out: ValidationResult, code: str, message: str, arm_label: str = "") -> None:
        out.errors.append(RuleFinding("error", code, arm_label, message))

    @staticmethod
    def _warn(out: ValidationResult, code: str, message: str, arm_label: str = "") -> None:
        out.warnings.append(RuleFinding("warning", code, arm_label, message))

    def _validate_suite_and_services(
        self,
        study: Study,
        arms: Sequence[StudyArm],
        out: ValidationResult,
        *,
        strict: bool,
        known_service_ids: set[str] | frozenset[str] | None,
    ) -> None:
        from inferbench.application.atom_catalog import _validate_override_fields
        from inferbench.domain.atom_registry import ATOM_DECLARATIONS
        from inferbench.domain.execution_policy import ExecutionPolicy

        emit = self._err if strict else self._warn
        suite_atoms = [str(a or "").strip() for a in (study.suite_spec.atoms or ())]
        suite_atom_set = {a for a in suite_atoms if a}
        for key in suite_atoms:
            if key == "env_probe":
                emit(out, "INVALID_SUITE_ATOM", "env_probe is a preflight diagnostic and cannot be a Study workload atom")
            elif key and key != "cache_cleanup" and key not in ATOM_DECLARATIONS:
                emit(out, "UNKNOWN_SUITE_ATOM", f"unknown benchmark atom: {key}")
        raw_overrides = getattr(study.suite_spec, "atom_overrides", None) or {}
        if raw_overrides:
            for ov_key, ov_val in raw_overrides.items():
                base_aid = str(ov_key).split(".", 1)[0]
                if base_aid not in suite_atom_set:
                    self._err(out, "UNKNOWN_OVERRIDE_ATOM", f"atom_overrides target {ov_key!r} is not in suite_spec.atoms")
                    continue
                if isinstance(ov_val, Mapping):
                    ov_warnings: list[str] = []
                    try:
                        _validate_override_fields(str(ov_key), ov_val, strict=True, warnings_out=ov_warnings)
                    except ValueError as exc:
                        self._err(out, "INVALID_ATOM_OVERRIDE", str(exc))
                    for msg in ov_warnings:
                        self._warn(out, "ATOM_OVERRIDE_WARN", msg)
        raw_ep = getattr(study.suite_spec, "execution_policy", None) or {}
        if raw_ep:
            try:
                ExecutionPolicy.from_mapping(dict(raw_ep), strict=True)
            except ValueError as exc:
                self._err(out, "INVALID_EXECUTION_POLICY", str(exc))
        scoring_pol = getattr(study, "scoring_policy", None)
        if scoring_pol is not None:
            for sw_atom in scoring_pol.stage_weights:
                if sw_atom not in suite_atom_set:
                    self._warn(
                        out,
                        "SCORING_WEIGHT_UNKNOWN_ATOM",
                        f"scoring_policy.stage_weights references atom {sw_atom!r} not in suite_spec.atoms",
                    )
            ctx_ov = raw_overrides.get("context_length_ladder") if isinstance(raw_overrides, Mapping) else None
            has_long_ctx = False
            if isinstance(ctx_ov, Mapping):
                stages_ov = ctx_ov.get("stages")
                if isinstance(stages_ov, (list, tuple)):
                    has_long_ctx = any(
                        isinstance(st, Mapping) and int(st.get("prompt_tokens") or 0) >= 65536
                        for st in stages_ov
                    )
                ctx_lens = ctx_ov.get("context_lengths")
                if not has_long_ctx and isinstance(ctx_lens, (list, tuple)):
                    has_long_ctx = any(int(v or 0) >= 65536 for v in ctx_lens)
            ttft_dim = next((d for d in scoring_pol.dimensions if d.metric == "ttft_p95_ms"), None)
            ttft_green = (
                ttft_dim.slo_band.green
                if (ttft_dim is not None and ttft_dim.slo_band is not None and ttft_dim.slo_band.enforcement != "diagnostic")
                else scoring_pol.goodput_slo_ttft_p95_ms
            )
            if has_long_ctx and ttft_green is not None and float(ttft_green) <= 2000.0:
                self._warn(
                    out,
                    "SLO_TTFT_TIGHT_FOR_LONG_CTX",
                    "context_length_ladder includes >=64K prompt_tokens while scoring_policy TTFT green <= 2000ms",
                )
        # Require non-empty and known service_id on bound/strict specs.
        seen_by_service: dict[str, list[StudyArm]] = {}
        for arm in arms:
            sid = str(arm.service_id or "").strip()
            if not sid:
                if strict:
                    self._warn(out, "MISSING_ARM_SERVICE_ID", f"arm {arm.label} has no bound service_id", arm.label)
                continue
            if known_service_ids is not None and sid not in known_service_ids:
                self._err(out, "UNKNOWN_ARM_SERVICE_ID", f"arm {arm.label} references unknown service_id: {sid}", arm.label)
            seen_by_service.setdefault(sid, []).append(arm)
        # Reject identical same-service arms that have zero differentiated parameters.
        for sid, group in seen_by_service.items():
            if len(group) < 2:
                continue
            sigs: dict[str, str] = {}
            for arm in group:
                sig = repr((
                    sorted((arm.cli_params or {}).items()),
                    sorted((arm.effective_server_info or {}).items()),
                    str(arm.engine or ""),
                ))
                if sig in sigs:
                    emit(
                        out,
                        "IDENTICAL_SAME_SERVICE_ARMS",
                        f"arms {sigs[sig]} and {arm.label} share service_id {sid} with identical parameters",
                        arm.label,
                    )
                else:
                    sigs[sig] = arm.label

    def _validate_topology(
        self,
        study: Study,
        tracks: Sequence[StudyTrack],
        waves: Sequence[StudyWave],
        arms: Sequence[StudyArm],
        out: ValidationResult,
    ) -> None:
        mode = study.topology_mode
        labels = [a.label for a in arms]
        if len(labels) != len(set(labels)):
            self._err(out, "DUPLICATE_ARM_LABEL", "arm labels must be unique within a study")
        if mode == StudyTopologyMode.TWO_ARM_AB and len(arms) != 2:
            self._err(out, "TWO_ARM_AB_REQUIRES_TWO_ARMS", "two_arm_ab requires exactly 2 arms")
        if mode == StudyTopologyMode.MULTI_ARM_MATRIX and len(arms) < 3:
            self._err(out, "MULTI_ARM_REQUIRES_THREE_ARMS", "multi_arm_matrix requires K >= 3 arms")
        if mode == StudyTopologyMode.MULTI_TRACK_TOURNAMENT:
            exploration = [t for t in tracks if t.track_kind == "exploration"]
            finals = [t for t in tracks if t.track_kind == "finals"]
            if len(exploration) < 2 or len(finals) != 1:
                self._err(
                    out,
                    "TOURNAMENT_TRACK_STRUCTURE",
                    "tournament requires >=2 exploration tracks and exactly 1 finals track",
                )
        if study.suite_spec.replicates < 1:
            self._err(out, "INVALID_REPLICATES", "suite_spec.replicates must be >= 1")
        if not study.suite_spec.atoms:
            self._warn(out, "EMPTY_SUITE_ATOMS", "suite_spec.atoms is empty")
        if mode == StudyTopologyMode.OFAT_ORTHOGONAL:
            for arm in arms:
                if arm.role != ArmRole.CONTROL and arm.parent_arm_id is None and not arm.parent_ref:
                    self._err(
                        out, "OFAT_PARENT_REQUIRED", "OFAT non-control arm requires parent_arm_id/parent_ref", arm.label
                    )

    def _validate_rules_and_dag(
        self, tracks: Sequence[StudyTrack], waves: Sequence[StudyWave], arms: Sequence[StudyArm], out: ValidationResult
    ) -> None:
        raw_arms: list[dict[str, Any]] = []
        for a in arms:
            raw_arms.append(
                {"label": a.label, "arm_id": a.arm_id, "parent_arm_id": a.parent_arm_id, "parent_ref": a.parent_ref}
            )
        track_by_id = {t.track_id: t for t in tracks}
        mapping: dict[str, dict[int, set[str]]] = {}
        for t in tracks:
            mapping.setdefault(t.name, {})
        for a in arms:
            w = next((w for w in waves if w.wave_id == a.wave_id), None)
            t = track_by_id.get(w.track_id) if w else None
            if t and w:
                mapping.setdefault(t.name, {}).setdefault(w.wave_no, set()).add(a.label)
        # Delayed refs must name existing tracks and wave numbers; add all target labels as DAG edges.
        for a in arms:
            ref = a.parent_ref or {}
            if isinstance(ref, Mapping) and ref:
                kind = ref.get("kind")
                track_name = str(ref.get("track", ""))
                if kind == "track_winner":
                    if track_name not in mapping:
                        self._err(
                            out, "PARENT_REF_INVALID", f"track_winner references missing track {track_name}", a.label
                        )
                elif kind == "wave_winner":
                    if track_name not in mapping:
                        self._err(
                            out, "PARENT_REF_INVALID", f"wave_winner references missing track {track_name}", a.label
                        )
                    for n in ref.get("wave_nos") or []:
                        if int(n) not in mapping.get(track_name, {}):
                            self._err(out, "PARENT_REF_INVALID", f"wave_winner references missing wave {n}", a.label)
                else:
                    self._err(out, "PARENT_REF_INVALID", f"unsupported parent_ref kind {kind}", a.label)
        try:
            validate_parent_refs(
                [{k: v for k, v in r.items() if k != "arm_id"} | {"arm_id": r["arm_id"]} for r in raw_arms], mapping
            )
        except ValueError as exc:
            self._err(out, "PARENT_REF_CYCLE", str(exc))
        for w in waves:
            try:
                validate_spawn_rules([r.to_dict() for r in w.spawn_rules])
            except ValueError as exc:
                self._err(out, "UNSAFE_SPAWN_RULE", str(exc))

    @staticmethod
    def _resolved(arm: StudyArm) -> dict[str, Any]:
        base = dict(arm.effective_server_info or {})
        base.update(arm.cli_params or {})
        if "speculative_algorithm" in (arm.cli_params or {}) and arm.cli_params.get("speculative_algorithm") is None:
            for k in ("speculative_block_size", "speculative_dspark_block_size"):
                base.pop(k, None)
        return base

    def _validate_ofat(self, study: Study, tracks: Sequence[StudyTrack], arms: Sequence[StudyArm], out: ValidationResult) -> None:
        if study.topology_mode != StudyTopologyMode.OFAT_ORTHOGONAL:
            return
        by_id = {a.arm_id: a for a in arms}
        track_by_ref = {t.track_id: t for t in tracks}
        track_by_ref.update({t.name: t for t in tracks})
        for arm in arms:
            parent = by_id.get(arm.parent_arm_id) if arm.parent_arm_id else None
            if parent is None and arm.parent_ref and arm.parent_ref.get("kind") == "track_winner":
                track = track_by_ref.get(str(arm.parent_ref.get("track")))
                if track is not None and track.winner_arm_id:
                    parent = by_id.get(track.winner_arm_id)
            if parent is None:
                continue
            mine, theirs = self._resolved(arm), self._resolved(parent)
            changed = {k for k in set(mine) | set(theirs) if mine.get(k) != theirs.get(k)}
            if not changed:
                continue
            if len(changed) == 1 or any(changed <= linked for linked in self.linked_param_pairs):
                continue
            self._warn(
                out,
                "OFAT_CONFOUNDING_WARN",
                f"arm {arm.label} modifies multiple variables vs parent: {sorted(changed)}",
                arm.label,
            )

    def _validate_engine(self, arms: Sequence[StudyArm], out: ValidationResult) -> None:
        for arm in arms:
            rule = self.engine_rules.get(str(arm.engine).lower())
            if rule is None:
                continue
            findings = rule.validate_static(dict(arm.cli_params or {}), dict(arm.effective_server_info or {}))
            for f in findings or []:
                item = RuleFinding(f.severity, f.code, f.arm_label or arm.label, f.message)
                if f.severity == "error":
                    out.errors.append(item)
                elif f.severity in ("warning", "warn"):
                    out.warnings.append(item)
