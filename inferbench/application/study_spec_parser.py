"""Canonical Study YAML/JSON spec parser separated from StudyService to respect LOC limits."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from inferbench.domain.policies import GuardrailPolicy
from inferbench.domain.routing_policy import DPRoutingPolicy
from inferbench.domain.scoring_policy import ScoringPolicy
from inferbench.domain.study import (
    ArmRole,
    ArmStatus,
    ArmSwitchMode,
    ComparabilityPolicy,
    HardwareAlignmentMode,
    ParetoAxisSpec,
    SpawnRuleSpec,
    Study,
    StudyArm,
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


def _ts() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _routing_policy(raw: Any) -> DPRoutingPolicy | None:
    return DPRoutingPolicy.from_dict(dict(raw)) if isinstance(raw, Mapping) else None


def _track_policy(raw: Any) -> TrackPolicy:
    data = dict(raw or {})
    return TrackPolicy(
        **{
            k: v
            for k, v in data.items()
            if k in {"require_same_host_same_window_hours", "inherit_track_winners", "post_winner_verification"}
        }
    )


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
    raw_sp = src.get("scoring_policy")
    scoring = ScoringPolicy.from_dict(raw_sp) if raw_sp else None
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
        scoring_policy=scoring,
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


__all__ = ["parse_study_spec"]
