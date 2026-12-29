"""Application service for canonical Study specs, aggregate, scorecards and finals."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from inferbench.domain.policies import GuardrailPolicy
from inferbench.domain.routing_policy import DPRoutingPolicy
from inferbench.domain.study import (
    ArmRole,
    ArmStatus,
    ArmSwitchMode,
    ArmVerdict,
    ComparabilityPolicy,
    HardwareAlignmentMode,
    ParetoAxisSpec,
    PendingGateKind,
    RoutingSplitPolicy,
    SpawnRuleSpec,
    Study,
    StudyArm,
    StudyArmRun,
    StudyFinalVerdict,
    StudyStatus,
    StudySuiteSpec,
    StudyTopologyMode,
    StudyTrack,
    StudyWave,
    TrackPolicy,
    TrackStatus,
    WaveStatus,
    new_study_id,
)
from inferbench.ports.errors import OptimisticLockError


def _ts() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _routing_policy(raw: Any) -> DPRoutingPolicy | None:
    return DPRoutingPolicy.from_dict(dict(raw)) if isinstance(raw, Mapping) else None


def parse_study_spec(
    data: Mapping[str, Any], *, owner_name: str = ""
) -> tuple[Study, list[StudyTrack], list[StudyWave], list[StudyArm]]:
    """Materialize canonical YAML/JSON dict into immutable domain objects with deterministic seq_no."""
    src = copy.deepcopy(dict(data or {}))
    if "spec" in src and isinstance(src["spec"], Mapping):
        src = copy.deepcopy(dict(src["spec"]))
    study_id = str(src.get("study_id") or new_study_id("STU"))
    now = _ts()
    suite = (
        StudySuiteSpec.from_dict(src.get("suite_spec"))
        if isinstance(src.get("suite_spec"), Mapping)
        else StudySuiteSpec()
    )
    guard = GuardrailPolicy.from_dict(src.get("guardrail_policy"))
    comp_raw = dict(src.get("comparability_policy") or {})
    comp = ComparabilityPolicy(
        **{
            k: v
            for k, v in comp_raw.items()
            if k
            in {
                "require_same_suite_checksum",
                "require_same_hardware_class_fingerprint",
                "forbid_mixed_semantic_scope",
                "finals_max_window_hours",
            }
        }
    )
    pareto = [ParetoAxisSpec.from_dict(a) for a in (src.get("pareto_axes") or [])]
    study = Study(
        study_id=study_id,
        name=str(src.get("name") or study_id),
        description=str(src.get("description") or ""),
        topology_mode=StudyTopologyMode(str(src.get("topology_mode") or "two_arm_ab")),
        status=StudyStatus(str(src.get("status") or "DRAFT")),
        owner_name=str(owner_name or src.get("owner_name") or ""),
        default_switch_mode=ArmSwitchMode(str(src.get("default_switch_mode") or "manual_gate")),
        hardware_alignment=HardwareAlignmentMode(str(src.get("hardware_alignment") or "same_host_serial")),
        common_invariants=dict(src.get("common_invariants") or {}),
        suite_spec=suite,
        guardrail_policy=guard,
        comparability_policy=comp,
        pareto_axes=pareto,
        final_verdict_type=StudyFinalVerdict(str(src.get("final_verdict_type") or "PENDING")),
        verdict_rationale=str(src.get("verdict_rationale") or ""),
        created_at=str(src.get("created_at") or now),
        updated_at=str(src.get("updated_at") or now),
    )
    tracks: list[StudyTrack] = []
    waves: list[StudyWave] = []
    arms: list[StudyArm] = []
    track_by_name: dict[str, StudyTrack] = {}
    arm_by_label: dict[str, StudyArm] = {}
    arm_parent_labels: dict[str, str] = {}
    seen_arm_ids: set[str] = set()
    for ti, raw_track in enumerate(src.get("tracks") or []):
        if not isinstance(raw_track, Mapping):
            raise ValueError("track entries must be mappings")
        name = str(raw_track.get("name") or f"track-{ti + 1}")
        track = StudyTrack(
            track_id=str(raw_track.get("track_id") or new_study_id("TRK")),
            study_id=study_id,
            seq_no=int(raw_track.get("seq_no") or ti + 1),
            name=name,
            track_kind=str(raw_track.get("track_kind") or "exploration"),
            status=TrackStatus(str(raw_track.get("status") or "DRAFT")),
            policy=_track_policy(raw_track.get("policy")),
            created_at=now,
            updated_at=now,
        )
        tracks.append(track)
        track_by_name[name] = track
        for wi, raw_wave in enumerate(raw_track.get("waves") or []):
            if not isinstance(raw_wave, Mapping):
                raise ValueError("wave entries must be mappings")
            wno = int(raw_wave.get("wave_no") or wi + 1)
            wave = StudyWave(
                wave_id=str(raw_wave.get("wave_id") or new_study_id("WAV")),
                track_id=track.track_id,
                wave_no=wno,
                name=str(raw_wave.get("name") or f"Wave {wno}"),
                status=WaveStatus(str(raw_wave.get("status") or "DRAFT")),
                spawn_rules=[SpawnRuleSpec.from_dict(r) for r in (raw_wave.get("spawn_rules") or [])],
                created_at=now,
                updated_at=now,
            )
            waves.append(wave)
            for ai, raw_arm in enumerate(raw_wave.get("arms") or []):
                if not isinstance(raw_arm, Mapping):
                    raise ValueError("arm entries must be mappings")
                label = str(raw_arm.get("label") or f"ARM-{len(arms) + 1}")
                raw_arm_id = str(raw_arm.get("arm_id") or "").strip()
                arm_id = raw_arm_id if (raw_arm_id and raw_arm_id not in seen_arm_ids) else new_study_id("ARM")
                seen_arm_ids.add(arm_id)
                purpose_text = str(raw_arm.get("purpose") or raw_arm.get("notes") or "")
                arm = StudyArm(
                    arm_id=arm_id,
                    study_id=study_id,
                    wave_id=wave.wave_id,
                    seq_no=int(raw_arm.get("seq_no") or ai + 1),
                    label=label,
                    role=ArmRole(str(raw_arm.get("role") or "challenger")),
                    status=ArmStatus(str(raw_arm.get("status") or "PENDING")),
                    switch_mode=ArmSwitchMode(str(raw_arm["switch_mode"])) if raw_arm.get("switch_mode") else None,
                    parent_arm_id=raw_arm.get("parent_arm_id"),
                    parent_ref=dict(raw_arm["parent_ref"]) if raw_arm.get("parent_ref") else None,
                    service_id=str(raw_arm.get("service_id") or ""),
                    engine=str(raw_arm.get("engine") or "sglang"),
                    cli_params=dict(raw_arm.get("cli_params") or {}),
                    effective_server_info=dict(raw_arm.get("effective_server_info") or {}),
                    routing_policy=_routing_policy(raw_arm.get("routing_policy")),
                    routing_sensitivity_override=raw_arm.get("routing_sensitivity_override"),
                    lightweight_atoms=[str(a) for a in (raw_arm.get("lightweight_atoms") or [])],
                    backfill_run_id=raw_arm.get("backfill_run_id"),
                    purpose=purpose_text,
                    expected_goal=str(raw_arm.get("expected_goal") or ""),
                    updated_at=now,
                )
                if raw_arm.get("parent_label"):
                    arm_parent_labels[arm.arm_id] = str(raw_arm["parent_label"])
                arms.append(arm)
                arm_by_label[label] = arm
    resolved: list[StudyArm] = []
    for arm in arms:
        label = arm_parent_labels.get(arm.arm_id)
        if label:
            parent = arm_by_label.get(label)
            if parent is None:
                raise ValueError(f"parent_label does not exist: {label}")
            arm = StudyArm(**{**arm.__dict__, "parent_arm_id": parent.arm_id})
        resolved.append(arm)
    return study, tracks, waves, resolved


def _track_policy(raw: Any) -> Any:
    from inferbench.domain.study import TrackPolicy

    data = dict(raw or {})
    return TrackPolicy(
        **{
            k: v
            for k, v in data.items()
            if k in {"require_same_host_same_window_hours", "inherit_track_winners", "post_winner_verification"}
        }
    )


class StudyService:
    def __init__(
        self,
        repo: Any,
        *,
        comparator: Any,
        validator: Any,
        orchestrator: Any | None = None,
        promoter: Any | None = None,
        run_repo: Any | None = None,
        publisher: Any | None = None,
        service_registry: Any | None = None,
    ) -> None:
        self.repo = repo
        self.comparator = comparator
        self.validator = validator
        self.orchestrator = orchestrator
        self.promoter = promoter
        self.run_repo = run_repo
        self.publisher = publisher
        self.service_registry = service_registry

    def _known_service_ids(self) -> set[str] | None:
        if self.service_registry is None:
            return None
        try:
            items = self.service_registry.list_services()
        except Exception:
            return None
        rows = items.get("services") if isinstance(items, Mapping) else items
        if not isinstance(rows, Sequence):
            return None
        out: set[str] = set()
        for item in rows:
            if isinstance(item, Mapping):
                sid = str(item.get("service_id") or item.get("id") or "").strip()
            else:
                sid = str(getattr(item, "service_id", "") or "").strip()
            if sid:
                out.add(sid)
        return out

    def _resolve_arm_engines(self, data: Mapping[str, Any], arms: list[StudyArm]) -> list[StudyArm]:
        if self.service_registry is None:
            return arms
        explicit_by_label: dict[str, bool] = {}
        src = data.get("spec") if isinstance(data.get("spec"), Mapping) else data
        for raw_track in src.get("tracks") or []:
            if not isinstance(raw_track, Mapping):
                continue
            for raw_wave in raw_track.get("waves") or []:
                if not isinstance(raw_wave, Mapping):
                    continue
                for raw_arm in raw_wave.get("arms") or []:
                    if isinstance(raw_arm, Mapping):
                        lbl = str(raw_arm.get("label") or "")
                        explicit_by_label[lbl] = bool(str(raw_arm.get("engine") or "").strip())
        resolved: list[StudyArm] = []
        for arm in arms:
            if arm.service_id and not explicit_by_label.get(arm.label, False):
                try:
                    svc = self.service_registry.get_service(arm.service_id)
                    eng = str(svc.get("engine") or "").strip().lower()
                    if eng and eng != "unknown":
                        arm = StudyArm(**{**arm.__dict__, "engine": eng})
                except Exception:
                    pass
            resolved.append(arm)
        return resolved

    def create(self, data: Mapping[str, Any], *, owner_name: str = "", validate: bool = False) -> dict[str, Any]:
        study, tracks, waves, arms = parse_study_spec(data, owner_name=owner_name)
        arms = self._resolve_arm_engines(data, arms)
        if validate and self.validator is not None:
            from inferbench.domain.study import StudyBundle

            known = self._known_service_ids()
            try:
                res = self.validator.validate(
                    StudyBundle(study, tracks, waves, arms),
                    known_service_ids=known,
                ).to_dict()
            except TypeError:
                res = self.validator.validate(StudyBundle(study, tracks, waves, arms)).to_dict()
            if not res["valid"]:
                formatted = "；".join(
                    f"[{e.get('code', 'VALIDATION')}] {e.get('message', e)}"
                    if isinstance(e, Mapping)
                    else str(e)
                    for e in res["errors"]
                )
                raise ValueError(f"方案校验未通过：{formatted}")
        self.repo.create_study(study, tracks, waves, arms)
        if any(a.backfill_run_id for a in arms):
            self._apply_backfill(study.study_id, data)
        bundle = self.repo.get_study(study.study_id)
        out = bundle.to_dict()
        out["resource_version"] = bundle.study.resource_version
        return out

    def _backfill_summaries(self, data: Mapping[str, Any], arm: Any) -> list[Mapping[str, Any]]:
        summaries = data.get("run_summaries") if isinstance(data.get("run_summaries"), Mapping) else {}
        for key in (arm.backfill_run_id, arm.arm_id, arm.label):
            value = summaries.get(key) if isinstance(summaries, Mapping) else None
            if isinstance(value, Mapping) and value:
                return [value]
            if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
                seq = [item for item in value if isinstance(item, Mapping) and item]
                if seq:
                    return seq
        if self.run_repo is not None and arm.backfill_run_id:
            try:
                run = self.run_repo.get_run(arm.backfill_run_id)
            except Exception:
                run = None
            summary = getattr(run, "summary", None) if run is not None else None
            if isinstance(summary, Mapping) and summary:
                return [dict(summary)]
        return []

    def _backfill_summary(self, data: Mapping[str, Any], arm: Any) -> Mapping[str, Any] | None:
        items = self._backfill_summaries(data, arm)
        return items[0] if items else None

    @staticmethod
    def _has_run_summary(value: Any) -> bool:
        if isinstance(value, Mapping):
            return bool(value)
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            return any(isinstance(item, Mapping) and bool(item) for item in value)
        return False

    def _apply_backfill(self, study_id: str, data: Mapping[str, Any]) -> None:
        bundle = self.repo.get_study(study_id)
        baseline = next((a for a in bundle.arms if a.role == ArmRole.CONTROL), None)
        base_summary = self._backfill_summary(data, baseline) if baseline is not None else None
        for arm in bundle.arms:
            if not arm.backfill_run_id:
                continue
            cur = self.repo.get_study(study_id).study
            self.repo.attach_arm_run(
                StudyArmRun(arm.arm_id, arm.backfill_run_id, 1, 1, "backfill", "COMPLETED", True),
                expected_study_version=cur.resource_version,
            )
            arm_summaries = self._backfill_summaries(data, arm)
            summary = arm_summaries[0] if arm_summaries else None
            verdict = ArmVerdict.PENDING
            detail: dict[str, Any] = {"backfill_run_id": arm.backfill_run_id}
            if arm_summaries:
                detail["summaries"] = [dict(s) for s in arm_summaries]
            if summary is None:
                verdict = ArmVerdict.INCOMPARABLE
                detail["comparability_warnings"] = [
                    {"code": "COMPARABILITY_RUN_MISSING", "message": "backfill run summary missing", "waived": False}
                ]
            elif baseline is not None and arm.arm_id != baseline.arm_id:
                if base_summary is None:
                    verdict = ArmVerdict.INCOMPARABLE
                    detail["comparability_warnings"] = [
                        {"code": "COMPARABILITY_UNKNOWN_LEGACY", "message": "baseline summary missing", "waived": False}
                    ]
                else:
                    result = self.comparator.guard.compare(
                        base_summary,
                        summary,
                        arm_id=arm.arm_id,
                        waivers=[],
                        require_same_node=bundle.study.hardware_alignment.value == "same_host_serial",
                    )
                    detail["comparability"] = result.status.value
                    detail["comparability_warnings"] = [w.to_dict() for w in result.warnings]
                    if result.status.value != "MATCH":
                        verdict = ArmVerdict.INCOMPARABLE
            cur = self.repo.get_study(study_id).study
            self.repo.update_arm(
                study_id,
                arm.arm_id,
                expected_study_version=cur.resource_version,
                updates={"status": ArmStatus.COMPLETED, "verdict": verdict, "verdict_detail": detail},
            )
    def get(self, study_id: str) -> dict[str, Any]:
        return self.repo.get_study(study_id).to_dict()

    def list(
        self,
        *,
        status: StudyStatus | None = None,
        topology_mode: StudyTopologyMode | None = None,
        owner_name: str | None = None,
    ) -> list[dict[str, Any]]:
        return [
            s.to_dict()
            for s in self.repo.list_studies(status=status, topology_mode=topology_mode, owner_name=owner_name)
        ]

    def patch(self, study_id: str, updates: Mapping[str, Any], *, expected_version: int) -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        if str(bundle.study.origin or "local") == "imported":
            raise ValueError(
                f"Imported study {study_id} is read-only for offline analysis and cannot be modified"
            )
        if bundle.study.status not in (StudyStatus.DRAFT, StudyStatus.WAITING_GATE):
            raise ValueError("only DRAFT or WAITING_GATE studies can be patched")
        allowed = {
            "name",
            "description",
            "owner_name",
            "common_invariants",
            "suite_spec",
            "guardrail_policy",
            "comparability_policy",
            "pareto_axes",
            "pareto_axes_json",
            "topology_mode",
            "default_switch_mode",
            "hardware_alignment",
            "final_verdict_type",
            "winner_arm_ids",
            "routing_split_policy",
            "verdict_rationale",
            "rollback_baseline_arm_id",
        }
        unknown = set(updates) - allowed
        if unknown:
            raise ValueError(f"unsupported or immutable study fields: {sorted(unknown)}")
        conv: dict[str, Any] = dict(updates)
        enum_fields = {
            "topology_mode": StudyTopologyMode,
            "default_switch_mode": ArmSwitchMode,
            "hardware_alignment": HardwareAlignmentMode,
            "final_verdict_type": StudyFinalVerdict,
        }
        for field_name, enum_type in enum_fields.items():
            if field_name in conv and conv[field_name] is not None and not isinstance(conv[field_name], enum_type):
                conv[field_name] = enum_type(str(conv[field_name]))
        if "suite_spec" in conv and isinstance(conv["suite_spec"], Mapping):
            conv["suite_spec"] = StudySuiteSpec.from_dict(conv["suite_spec"])
        if "guardrail_policy" in conv and isinstance(conv["guardrail_policy"], Mapping):
            conv["guardrail_policy"] = GuardrailPolicy.from_dict(dict(conv["guardrail_policy"]))
        if "pareto_axes_json" in conv:
            import json

            raw_axes = conv.pop("pareto_axes_json")
            if "pareto_axes" not in conv:
                conv["pareto_axes"] = json.loads(raw_axes)
        if "pareto_axes" in conv:
            conv["pareto_axes"] = [
                ParetoAxisSpec.from_dict(a) if isinstance(a, Mapping) else a for a in conv["pareto_axes"]
            ]
        if "routing_split_policy" in conv and isinstance(conv["routing_split_policy"], Mapping):
            conv["routing_split_policy"] = RoutingSplitPolicy(**dict(conv["routing_split_policy"]))
        if "comparability_policy" in conv and isinstance(conv["comparability_policy"], Mapping):
            conv["comparability_policy"] = ComparabilityPolicy(
                **{
                    k: v
                    for k, v in conv["comparability_policy"].items()
                    if k
                    in {
                        "require_same_suite_checksum",
                        "require_same_hardware_class_fingerprint",
                        "forbid_mixed_semantic_scope",
                        "finals_max_window_hours",
                    }
                }
            )
        self.repo.update_study(study_id, expected_version=expected_version, updates=conv)
        return self.repo.get_study(study_id).to_dict()

    def validate(self, study_id: str) -> dict[str, Any]:
        return self.validator.validate(self.repo.get_study(study_id)).to_dict()

    def scorecard(
        self,
        study_id: str,
        *,
        baseline_arm_ref: str | None = None,
        stage_filter: str | None = None,
        pareto_axes: Sequence[ParetoAxisSpec] | None = None,
        run_summaries: Mapping[str, Any] | None = None,
        request_traces: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        baseline_id = None
        if baseline_arm_ref:
            arm = bundle.find_arm(baseline_arm_ref)
            if arm is None:
                raise KeyError(baseline_arm_ref)
            baseline_id = arm.arm_id
        if run_summaries is None and self.run_repo is not None and hasattr(self.run_repo, "get_run"):
            loaded, arm_by_id = {}, {a.arm_id: a for a in bundle.arms}
            for ar in bundle.arm_runs:
                if ar.status != "COMPLETED" or ar.run_kind not in ("primary", "retry", "backfill"):
                    continue
                vdet = (arm_by_id[ar.arm_id].verdict_detail or {}) if ar.arm_id in arm_by_id else {}
                rep = (vdet.get("replicate_runs") or {}).get(ar.run_id)
                if isinstance(rep, Mapping) and isinstance(rep.get("summary"), Mapping):
                    loaded[ar.run_id] = dict(rep["summary"])
                    continue
                raw = getattr(self.run_repo.get_run(ar.run_id), "summary", None)
                if isinstance(raw, Mapping) and raw:
                    am = vdet.get("summary") if isinstance(vdet.get("summary"), Mapping) else {}
                    keys = ("suite_checksum", "total_allocated_gpus", "hardware_class_fingerprint", "node_identity", "extra")
                    loaded[ar.run_id] = {**{k: am[k] for k in keys if k in am}, **raw}
            run_summaries = loaded or None
        card = self.comparator.evaluate_study(
            bundle,
            baseline_arm_id=baseline_id,
            stage_filter=stage_filter,
            pareto_axes=list(pareto_axes) if pareto_axes is not None else None,
            run_summaries=run_summaries,
            request_traces=request_traces,
        )
        return card.to_dict() if hasattr(card, "to_dict") else dict(card)

    def aggregate(self, payload: Mapping[str, Any], *, owner_name: str = "", require_existing_runs: bool = False) -> dict[str, Any]:
        spec = dict(payload)
        run_summaries: dict[str, Any] = dict(spec.get("run_summaries") or {})
        raw_arms = list(spec.get("arms") or [])
        tracks_in = spec.get("tracks")
        if not tracks_in:
            parsed_arms = []
            seen_labels: set[str] = set()
            for idx, item in enumerate(raw_arms):
                if isinstance(item, str):
                    label, run_id = f"ARM-{idx + 1}", item
                    role = "challenger"
                else:
                    run_id = str(item.get("run_id") or item.get("id") or "")
                    label = str(item.get("label") or f"ARM-{idx + 1}")
                    role = str(item.get("role") or ("control" if idx == 0 else "challenger"))
                if not run_id:
                    raise ValueError("aggregate arm requires run_id")
                if label in seen_labels:
                    raise ValueError(f"duplicate arm label in aggregate: {label}")
                seen_labels.add(label)
                db_run = self.run_repo.get_run(run_id) if self.run_repo is not None else None
                if db_run is not None:
                    status_val = getattr(db_run.status, "value", str(db_run.status or "")).upper()
                    if require_existing_runs and (status_val != "COMPLETED" or not db_run.summary):
                        raise ValueError(f"Run {run_id} must be COMPLETED with a non-empty summary")
                    if db_run.summary:
                        # Prefer authoritative persisted summary over any client-supplied value.
                        run_summaries[label] = dict(db_run.summary)
                else:
                    has_inline = (
                        self._has_run_summary(run_summaries.get(label))
                        or self._has_run_summary(run_summaries.get(run_id))
                        or (isinstance(item, Mapping) and self._has_run_summary(item.get("summary")))
                    )
                    if require_existing_runs and not has_inline:
                        raise KeyError(f"Run not found: {run_id}")
                    if isinstance(item, Mapping) and item.get("summary") is not None and not self._has_run_summary(run_summaries.get(label)):
                        run_summaries[label] = item["summary"]
                parsed_arms.append(
                    {
                        "label": label,
                        "role": role,
                        "backfill_run_id": run_id,
                        "engine": str((item.get("engine") if isinstance(item, Mapping) else None) or "httpx"),
                    }
                )
            spec["tracks"] = [
                {
                    "name": "exploration",
                    "track_kind": "exploration",
                    "waves": [{"wave_no": 1, "name": "Wave 1", "arms": parsed_arms}],
                }
            ]
            spec["topology_mode"] = spec.get("topology_mode") or (
                "two_arm_ab" if len(parsed_arms) == 2 else "multi_arm_matrix"
            )
        if isinstance(spec.get("spec"), Mapping):
            inner = dict(spec["spec"])
            inner["status"] = "ANALYZING"
            spec["spec"] = inner
        spec["status"] = "ANALYZING"
        study, tracks, waves, arms = parse_study_spec(spec, owner_name=owner_name)
        self.repo.create_study(study, tracks, waves, arms)
        if any(a.backfill_run_id for a in arms):
            self._apply_backfill(study.study_id, {"run_summaries": run_summaries})
        cur = self.repo.get_study(study.study_id)
        card = self.comparator.evaluate_study(cur, run_summaries=run_summaries).to_dict()
        for row in card.get("rows") or []:
            current = self.repo.get_study(study.study_id)
            arm = current.find_arm(str(row.get("arm_id") or ""))
            if arm is None:
                continue
            latest = current.study
            detail: dict[str, Any] = {"scorecard": row, "metrics": row.get("metrics", {})}
            arm_summaries = self.comparator.resolve_arm_summaries(current, arm, run_summaries)
            detail["summaries"] = [dict(s) for s in arm_summaries]
            if arm.verdict == ArmVerdict.INCOMPARABLE:
                detail.update({k: v for k, v in (arm.verdict_detail or {}).items() if k.startswith("comparability")})
            self.repo.update_arm(
                study.study_id,
                arm.arm_id,
                expected_study_version=latest.resource_version,
                updates={
                    "verdict": ArmVerdict.INCOMPARABLE if arm.verdict == ArmVerdict.INCOMPARABLE else ArmVerdict(row["verdict"]),
                    "verdict_detail": detail,
                },
            )
        latest = self.repo.get_study(study.study_id).study
        final_updates = {
            "final_verdict_type": StudyFinalVerdict(card.get("final_verdict", "INCONCLUSIVE")),
            "verdict_rationale": str((card.get("verdict_detail") or {}).get("rationale", "")),
        }
        if card.get("final_verdict") == StudyFinalVerdict.PENDING.value:
            study2 = self.repo.update_study(study.study_id, expected_version=latest.resource_version, updates=final_updates)
        else:
            study2 = self.repo.transition_study(
                study.study_id, expected_version=latest.resource_version, new_status=StudyStatus.COMPLETED,
                updates=final_updates,
            )
        bundle = self.repo.get_study(study.study_id).to_dict()
        bundle["scorecard"] = card
        bundle["resource_version"] = study2.resource_version
        return bundle

    def select_winner(
        self,
        study_id: str,
        track_ref: str,
        *,
        winner_arm_refs: Sequence[str],
        expected_version: int,
        final_verdict_type: str | None = None,
        routing_split_policy: Mapping[str, Any] | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        track = bundle.find_track(track_ref)
        if track is None:
            raise KeyError(track_ref)
        if not winner_arm_refs:
            raise ValueError("winner_arm_refs is required")
        ids, live_rows = [], None
        for ref in winner_arm_refs:
            arm = bundle.find_arm(ref)
            if arm is None:
                raise KeyError(ref)
            detail = arm.verdict_detail or {}
            score_row = detail.get("scorecard") if isinstance(detail.get("scorecard"), Mapping) else {}
            eff_verdict, eff_comp = arm.verdict.value, (score_row.get("comparability") or detail.get("comparability"))
            if arm.status == ArmStatus.COMPLETED and arm.verdict == ArmVerdict.PENDING:
                live_rows = live_rows if live_rows is not None else {r["arm_id"]: r for r in (self.scorecard(study_id).get("rows") or [])}
                lr = live_rows.get(arm.arm_id) or {}
                eff_verdict, eff_comp = str(lr.get("verdict") or eff_verdict), lr.get("comparability") or eff_comp
            if arm.status != ArmStatus.COMPLETED or eff_verdict not in ("PASS_GREEN", "PASS_YELLOW"):
                raise ValueError(f"arm {arm.label} is not compliant: {eff_verdict}")
            if score_row.get("auto_promotable") is False or eff_comp == "UNKNOWN_LEGACY":
                raise ValueError(f"arm {arm.label} is comparability-blocked (UNKNOWN_LEGACY) and not auto-promotable")
            in_track = any(
                w.wave_id == arm.wave_id and w.track_id == track.track_id for w in bundle.waves
            )
            if not in_track:
                raise ValueError(f"arm {arm.label} does not belong to track {track.name}")
            ids.append(arm.arm_id)
        if len(set(ids)) != len(ids):
            raise ValueError("winner_arm_refs must contain unique arms")
        fv = final_verdict_type or ("SINGLE_WINNER" if len(ids) == 1 else "DUAL_POOL_COMPLEMENTARY")
        StudyFinalVerdict(fv)
        if StudyFinalVerdict(fv) == StudyFinalVerdict.INCONCLUSIVE:
            raise ValueError("INCONCLUSIVE cannot be selected as a winner")
        if (len(ids) == 1 and fv == StudyFinalVerdict.DUAL_POOL_COMPLEMENTARY.value) or (
            len(ids) > 1 and fv == StudyFinalVerdict.SINGLE_WINNER.value
        ):
            raise ValueError("final_verdict_type is inconsistent with winner_arm_refs")
        if fv == StudyFinalVerdict.DUAL_POOL_COMPLEMENTARY.value and len(ids) != 2:
            raise ValueError("DUAL_POOL_COMPLEMENTARY requires exactly two unique winner arms")
        updates: dict[str, Any] = {
            "winner_arm_ids": ids,
            "final_verdict_type": StudyFinalVerdict(fv),
            "verdict_rationale": reason,
        }
        if routing_split_policy:
            from inferbench.domain.study import RoutingSplitPolicy

            domain_policy = RoutingSplitPolicy(**dict(routing_split_policy))
            if domain_policy.split_concurrency_c_star < 1 or domain_policy.hysteresis_band < 0:
                raise ValueError("routing_split_policy has invalid concurrency boundaries")
            if domain_policy.low_concurrency_arm_id not in ids or domain_policy.high_concurrency_arm_id not in ids:
                raise ValueError("routing_split_policy arms must be selected winners")
            if domain_policy.fallback_arm_id and domain_policy.fallback_arm_id not in ids:
                raise ValueError("routing_split_policy fallback must be a selected winner")
            updates["routing_split_policy"] = domain_policy
        elif fv == StudyFinalVerdict.DUAL_POOL_COMPLEMENTARY.value:
            raise ValueError("DUAL_POOL_COMPLEMENTARY requires routing_split_policy")
        study = self.repo.update_study(study_id, expected_version=expected_version, updates=updates)
        track2 = self.repo.update_track(
            study_id,
            track.track_id,
            expected_study_version=study.resource_version,
            updates={"winner_arm_id": ids[0], "status": "COMPLETED"},
        )
        current = self.repo.get_study(study_id)
        return {
            "study": current.study.to_dict(),
            "track": track2.to_dict(),
            "resource_version": current.study.resource_version,
        }

    def promote_wave(self, study_id: str, wave_ref: str, *, expected_version: int | None = None) -> dict[str, Any]:
        if self.promoter is None:
            raise ValueError("wave promoter not configured")
        bundle = self.repo.get_study(study_id)
        wave = next((w for w in bundle.waves if w.wave_id == wave_ref or w.name == wave_ref), None)
        if wave is None:
            raise KeyError(wave_ref)
        return self.promoter.evaluate_and_propose(study_id, wave.wave_id, expected_version=expected_version)

    def assemble_finals(self, study_id: str, *, expected_version: int | None = None, actor_name: str = "human") -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        study = bundle.study
        if expected_version is not None and study.resource_version != expected_version:
            raise OptimisticLockError("study resource_version mismatch")
        finals = next((t for t in bundle.tracks if t.track_kind == "finals"), None)
        ver = study.resource_version if expected_version is None else expected_version
        if finals is None:
            finals = StudyTrack(
                new_study_id("TRK"),
                study_id,
                max((t.seq_no for t in bundle.tracks), default=0) + 1,
                "Finals",
                "finals",
                TrackStatus.DRAFT,
                policy=TrackPolicy(
                    require_same_host_same_window_hours=float(study.comparability_policy.finals_max_window_hours),
                    inherit_track_winners=[t.name for t in bundle.tracks if t.track_kind == "exploration"],
                ),
            )
            self.repo.add_track(study_id, finals, expected_study_version=ver)
            bundle = self.repo.get_study(study_id)
        existing_wave = next((w for w in bundle.waves if w.track_id == finals.track_id and w.wave_no == 1), None)
        if existing_wave and any(a.wave_id == existing_wave.wave_id for a in bundle.arms):
            return {
                "study": study.to_dict(),
                "resource_version": study.resource_version,
                "finals_track": finals.to_dict(),
                "wave": existing_wave.to_dict(),
                "arms": [a.to_dict() for a in bundle.arms if a.wave_id == existing_wave.wave_id],
            }
        # Resolve one finalist per exploration track from the locked winner or latest verdicts.
        finals_arms: list[StudyArm] = []
        for track in bundle.tracks:
            if track.track_kind != "exploration":
                continue
            winner = bundle.find_arm(track.winner_arm_id) if track.winner_arm_id else None
            if winner is None:
                raise ValueError(f"exploration track {track.name} has no locked winner for Finals")
            finals_arms.append(
                StudyArm(
                    arm_id=new_study_id("ARM"),
                    study_id=study_id,
                    wave_id="",
                    seq_no=len(finals_arms) + 1,
                    label=f"F-{winner.label}",
                    role=ArmRole.FINALIST,
                    status=ArmStatus.PENDING,
                    parent_arm_id=winner.arm_id,
                    service_id=winner.service_id,
                    engine=winner.engine,
                    cli_params=dict(winner.cli_params),
                    effective_server_info=dict(winner.effective_server_info),
                    routing_policy=winner.routing_policy,
                    routing_sensitivity_override=winner.routing_sensitivity_override,
                )
            )
        if not finals_arms:
            raise ValueError("no compliant finalist available")
        if existing_wave is None:
            wave = StudyWave(new_study_id("WAV"), finals.track_id, 1, "Finals Championship", WaveStatus.PROPOSED)
            ver2 = self.repo.get_study(study_id).study.resource_version
            self.repo.add_wave(
                study_id,
                finals.track_id,
                wave,
                [StudyArm(**{**a.__dict__, "wave_id": wave.wave_id}) for a in finals_arms],
                expected_study_version=ver2,
            )
        else:
            wave = existing_wave
            ver2 = self.repo.get_study(study_id).study.resource_version
            self.repo.add_arms(
                study_id,
                wave.wave_id,
                [StudyArm(**{**a.__dict__, "wave_id": wave.wave_id}) for a in finals_arms],
                expected_study_version=ver2,
            )
        cur = self.repo.get_study(study_id)
        if cur.study.status in (StudyStatus.COMPLETED, StudyStatus.ANALYZING):
            self.repo.transition_study(
                study_id,
                expected_version=cur.study.resource_version,
                new_status=StudyStatus.WAITING_GATE,
                pending_gate_kind=PendingGateKind.TRACK_WINNER,
                pending_target_id=finals.track_id,
            )
        return {
            "study": self.repo.get_study(study_id).study.to_dict(),
            "resource_version": self.repo.get_study(study_id).study.resource_version,
            "finals_track": finals.to_dict(),
            "wave": wave.to_dict(),
            "arms": [a.to_dict() for a in self.repo.get_study(study_id).arms if a.wave_id == wave.wave_id],
        }
